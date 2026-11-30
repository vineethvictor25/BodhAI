"""Conversations group independent native threads without sharing execution authority."""
from copy import deepcopy
from pathlib import Path
import tempfile
import time
import unittest
import uuid

from fastapi.testclient import TestClient
from langgraph_impl.api import create_app
from langgraph_impl.demo import create_demo
from langgraph_impl.persistence import ReviewStore
from langgraph_impl.storage import Database
from langgraph_impl.workflow import LangGraphWorkflow
from langgraph_impl.tests.auth_helpers import sign_in_admin,PASSWORD
from langgraph_impl.tests.test_nonblocking import DeterministicModel


class ConversationStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'records.db';self.clock=[1000]
        self.store=ReviewStore(self.path,ttl_seconds=100,clock=lambda:self.clock[0])

    def job(self,conversation=None,owner='alice',source='sample',stamp='scope'):
        return {'id':uuid.uuid4().hex,'owner_id':owner,'source':source,'access_stamp':stamp,
                'question':'Count orders','status':'queued','conversation_id':conversation}

    def test_new_questions_create_or_join_a_conversation_and_have_distinct_jobs(self):
        first=self.job();self.store.register_submission(first)
        second=self.job(first['conversation_id']);self.store.register_submission(second)
        other=self.job();self.store.register_submission(other)
        self.assertNotEqual(first['id'],second['id'])
        self.assertNotEqual(first['conversation_id'],other['conversation_id'])
        reopened=ReviewStore(self.path,ttl_seconds=100,clock=lambda:self.clock[0])
        self.assertEqual(set(reopened.conversation_queries(first['conversation_id'],'alice','scope')),{first['id'],second['id']})
        self.assertEqual(len(reopened.conversations('alice','scope')),2)
        self.assertEqual(reopened.query(first['id'])['conversation_id'],first['conversation_id'])

    def test_atomic_membership_rejects_other_owner_source_deleted_and_expired(self):
        first=self.job();self.store.register_submission(first);cid=first['conversation_id']
        for owner,source in [('bob','sample'),('alice','another')]:
            bad=self.job(cid,owner,source)
            with self.assertRaises(ValueError):self.store.register_submission(bad)
            self.assertIsNone(self.store.metadata(bad['id']))
        self.store.delete_conversation(cid,'alice')
        with self.assertRaises(ValueError):self.store.register_submission(self.job(cid))
        first=self.job();self.store.register_submission(first);self.clock[0]+=101
        with self.assertRaises(ValueError):self.store.register_submission(self.job(first['conversation_id']))

    def test_current_scope_filters_history_and_owner_cannot_read_another_account(self):
        first=self.job();self.store.register_submission(first);cid=first['conversation_id']
        self.assertEqual(self.store.conversations('bob','scope'),[])
        self.assertIsNone(self.store.conversation(cid,'bob'))
        self.assertEqual(self.store.conversation_queries(cid,'bob','scope'),[])
        self.assertEqual(self.store.conversation_queries(cid,'alice','revoked'),[])
        self.assertEqual(self.store.conversations('alice','revoked'),[])
        self.assertIsNone(self.store.delete_conversation(cid,'bob'))
        self.assertTrue(self.store.is_live(first['id']))

    def test_conversation_deadline_bounds_later_queries_and_expiry_removes_membership(self):
        first=self.job();self.store.register_submission(first);self.clock[0]+=50
        second=self.job(first['conversation_id']);self.store.register_submission(second)
        self.assertEqual(self.store.metadata(first['id'])['expires'],self.store.metadata(second['id'])['expires'])
        self.clock[0]+=51;self.store.maintenance()
        self.assertIsNone(self.store.conversation(first['conversation_id'],'alice'))
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM conversation_queries').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM conversations').fetchone()[0],0)

    def test_deletion_cascades_to_feedback_checkpoints_and_prevents_late_writes(self):
        from langgraph_impl.graph_persistence import JobCheckpointSaver
        first=self.job();self.store.register_submission(first)
        self.store.feedback(first['id'],'helpful','sql','Review')
        saver=JobCheckpointSaver(self.store,first['id'],'alice','sample','scope')
        self.store.delete_conversation(first['conversation_id'],'alice')
        self.assertFalse(self.store.save_query(first))
        with self.assertRaises(PermissionError):saver.get_tuple(saver.config())
        with self.store.connect() as conn:
            for table in ('feedback','query_progress','lg_jobs','lg_checkpoints','lg_writes','conversation_queries'):
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM '+table).fetchone()[0],0)

    def test_existing_owned_history_is_adopted_without_exposing_legacy_records(self):
        old=self.job();old.pop('conversation_id');self.store.register(old);self.store.save_query(old)
        reopened=ReviewStore(self.path,ttl_seconds=100,clock=lambda:self.clock[0])
        self.assertEqual(reopened.query(old['id'])['conversation_id'],old['id'])
        self.assertEqual(reopened.conversation_queries(old['id'],'alice','scope'),[old['id']])
        self.assertEqual(reopened.conversation_queries(old['id'],'bob','scope'),[])

    def test_owner_history_clear_removes_all_conversations(self):
        first=self.job();self.store.register_submission(first)
        self.store.delete_owner('alice')
        self.assertIsNone(self.store.conversation(first['conversation_id'],'alice'))


class ConversationApiTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);create_demo(self.root/'sales.db',expanded=False)
        self.db=Database(self.root/'sales.db');self.calls=[];self.closed_models=0
        self.records=self.root/'records.db'
        self.app=self.make_app();self.client=self.enterContext(TestClient(self.app))
        self.user=sign_in_admin(self.client)

    def make_app(self):
        return create_app(self.db,workflow_factory=lambda query:LangGraphWorkflow(self.db,model_factory=lambda role:DeterministicModel(self)),record_path=self.records)

    def post(self,cid=None,key=None):
        response=self.client.post('/api/queries',json={'question':'How many orders?',**({'conversation_id':cid} if cid else {})},headers={'Idempotency-Key':key} if key else {})
        self.assertEqual(response.status_code,202,response.text)
        return response.json()

    def wait(self,key,status):
        for _ in range(200):
            job=self.client.get('/api/queries/'+key).json()
            if job['status']==status:return job
            time.sleep(.02)
        self.fail(str(job))

    def test_two_questions_have_separate_native_threads_and_approval_controls(self):
        first=self.post();cid=first['conversation_id'];self.wait(first['id'],'awaiting_confirmation')
        second=self.post(cid);self.wait(second['id'],'awaiting_confirmation')
        store=self.app.state.records
        a=store.progress(first['id'])['graph_checkpoint']['thread_id']
        b=store.progress(second['id'])['graph_checkpoint']['thread_id']
        self.assertEqual(a,first['id']);self.assertEqual(b,second['id']);self.assertNotEqual(a,b)
        self.client.post('/api/queries/'+first['id']+'/cancel',json={})
        self.assertEqual(self.client.get('/api/queries/'+second['id']).json()['status'],'awaiting_confirmation')
        second=self.client.get('/api/queries/'+second['id']).json()
        self.client.post('/api/queries/'+second['id']+'/confirm',json={'version':second['confirmation']['version'],'tables':['orders']})
        sql=self.wait(second['id'],'awaiting_sql_approval')['sql_approval']
        self.client.post('/api/queries/'+second['id']+'/approve-sql',json={'version':sql['version'],'fingerprint':sql['fingerprint'],'decision':'approve'})
        self.wait(second['id'],'completed')
        self.assertEqual(len(self.client.get('/api/conversations/'+cid).json()['queries']),2)

    def test_restart_pagination_and_idempotency_keep_conversation_membership(self):
        first=self.post(key='conversation-test-retry-001');self.wait(first['id'],'awaiting_confirmation')
        replay=self.post(key='conversation-test-retry-001')
        self.assertEqual(first['conversation_id'],replay['conversation_id']);self.assertEqual(first['id'],replay['id'])
        second=self.post(first['conversation_id']);self.wait(second['id'],'awaiting_confirmation')
        with TestClient(self.make_app()) as restarted:
            sign_in_admin(restarted)
            listing=restarted.get('/api/conversations').json()['conversations']
            self.assertEqual(len(listing),1);self.assertEqual(listing[0]['query_count'],2)
            page=restarted.get('/api/conversations/'+first['conversation_id']+'?limit=1').json()
            self.assertEqual(len(page['queries']),1);self.assertEqual(page['next_offset'],1)
            page2=restarted.get('/api/conversations/'+first['conversation_id']+'?limit=1&offset=1').json()
            self.assertNotEqual(page['queries'][0]['id'],page2['queries'][0]['id'])
            self.assertEqual(page['queries'][0]['status'],'recoverable')

    def test_other_account_cannot_list_open_join_or_delete(self):
        first=self.post();self.wait(first['id'],'awaiting_confirmation');cid=first['conversation_id']
        with TestClient(self.app) as other:
            response=other.post('/api/auth/register',json={'username':'otheruser','password':PASSWORD,'source':'sample','domain':'sales'})
            self.assertEqual(response.status_code,200,response.text)
            other.headers['X-CSRF-Token']=response.json()['csrf_token']
            self.assertEqual(other.get('/api/conversations').json()['conversations'],[])
            self.assertEqual(other.get('/api/conversations/'+cid).status_code,404)
            self.assertEqual(other.post('/api/queries',json={'question':'Count','conversation_id':cid}).status_code,404)
            self.assertEqual(other.post('/api/conversations/'+cid+'/delete',json={}).status_code,404)

    def test_delete_cancels_jobs_cascades_and_idempotency_does_not_resurrect(self):
        first=self.post(key='conversation-delete-001');self.wait(first['id'],'awaiting_confirmation')
        cid=first['conversation_id']
        response=self.client.post('/api/conversations/'+cid+'/delete',json={})
        self.assertEqual(response.json()['deleted_count'],1)
        self.assertEqual(self.client.get('/api/queries/'+first['id']).status_code,404)
        self.assertEqual(self.client.get('/api/conversations/'+cid).status_code,404)
        retry=self.client.post('/api/queries',json={'question':'How many orders?'},headers={'Idempotency-Key':'conversation-delete-001'})
        self.assertEqual(retry.status_code,410)
        self.assertEqual(self.client.post('/api/queries',json={'question':'Count','conversation_id':cid}).status_code,404)

    def test_source_changes_and_reused_keys_for_another_conversation_are_rejected(self):
        first=self.post(key='conversation-source-001');self.wait(first['id'],'awaiting_confirmation')
        cid=first['conversation_id']
        response=self.client.post('/api/queries',json={'question':'Count','source':'other','conversation_id':cid})
        self.assertEqual(response.status_code,409)
        response=self.client.post('/api/queries',json={'question':'How many orders?','conversation_id':cid},headers={'Idempotency-Key':'conversation-source-001'})
        self.assertEqual(response.status_code,409)
        self.assertEqual(self.client.get('/api/conversations').json()['conversations'][0]['query_count'],1)

    def test_invalid_ids_and_page_bounds_are_rejected(self):
        self.assertEqual(self.client.get('/api/conversations?limit=101').status_code,422)
        self.assertEqual(self.client.get('/api/conversations?offset=-1').status_code,422)
        self.assertEqual(self.client.post('/api/queries',json={'question':'Count','conversation_id':'client-chosen-thread'}).status_code,422)
