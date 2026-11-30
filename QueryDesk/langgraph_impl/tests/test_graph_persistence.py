"""Native checkpoint durability, privacy, lifecycle and authorization boundaries."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Overwrite
from langgraph_impl.demo import create_demo
from langgraph_impl.storage import Database
from langgraph_impl.persistence import ReviewStore
from langgraph_impl.graph_persistence import JobCheckpointSaver,SafeGraphSerializer,finish_storage
from langgraph_impl.pii import LocalCipher,initialize_key,PREFIX
from langgraph_impl.contracts import Approval
from langgraph_impl.workflow import LangGraphWorkflow
from langgraph_impl.tests.test_nonblocking import DeterministicModel
from langgraph_impl.api import QueryJobs,QueryInput


class GraphPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);create_demo(self.root/'data.db',expanded=False)
        self.database=Database(self.root/'data.db');self.records=ReviewStore(self.root/'records.db')
        self.job={'id':'query_one','owner_id':'alice','source':'sample','access_stamp':'1:1'}
        self.records.register(self.job)
        self.calls=[];self.closed_models=0;self.revoked=False
        self.saver=self.make_saver()

    def guard(self):
        if self.revoked:raise PermissionError('Current access revoked')

    def make_saver(self,records=None,**kwargs):
        return JobCheckpointSaver(records or self.records,self.job['id'],'alice','sample','1:1',self.guard,**kwargs)

    def flow(self,saver=None):
        return LangGraphWorkflow(self.database,model_factory=lambda role:DeterministicModel(self)).bind_checkpointer(saver or self.saver)

    def tables(self):return self.flow().advance('How many orders?')

    def sql(self,tables=None):
        return self.flow().advance('How many orders?',state=(tables or self.tables())['state'],decision={'kind':'tables','tables':['orders']})

    def envelope(self,outcome):
        return {'version':1,'state':outcome['state'],'kind':outcome['waiting'],'proposal':outcome['proposal'],
            'limits':{'attempts':3,'model_calls':40},'graph_checkpoint':outcome['graph_checkpoint']}

    def test_real_compiled_graph_exposes_durable_native_state_and_history(self):
        result=self.tables();self.assertIsInstance(self.saver,BaseCheckpointSaver)
        graph=self.flow().build_graph(review_mode=True,checkpointer=self.saver)
        snapshot=graph.get_state(self.saver.config())
        self.assertEqual(snapshot.values['pause'],'tables');self.assertEqual(snapshot.next,())
        self.assertGreater(len(list(graph.get_state_history(self.saver.config()))),2)
        self.assertEqual(self.saver.restore_state(result['graph_checkpoint']),result['state'])
        self.assertEqual(self.calls,['IntentOutput','SchemaSelection'])

    def test_new_store_and_workflow_restore_native_review_without_model_or_data_calls(self):
        outcome=self.sql();checkpoint=self.envelope(outcome);calls=len(self.calls)
        restarted=ReviewStore(self.records.filename)
        saver=self.make_saver(restarted)
        with patch.object(self.database,'execute',side_effect=AssertionError('Review must not execute SQL')):
            restored=self.flow(saver).recover_review('How many orders?',checkpoint)
        self.assertEqual(restored['kind'],'sql');self.assertEqual(len(self.calls),calls)
        self.assertEqual(restored['graph_checkpoint'],outcome['graph_checkpoint'])

    def test_execution_never_writes_native_checkpoints_or_result_cells(self):
        review=self.sql();count=len(list(self.saver.list(self.saver.config())))
        raw_execute=self.database.execute
        def execute(*args,**kwargs):
            result=raw_execute(*args,**kwargs)
            result.update(columns=['protected_value'],rows=[['PRIVATE_RESULT_SENTINEL']],returned_rows=1)
            return result
        with patch.object(self.database,'execute',side_effect=execute),patch.object(self.saver,'put',side_effect=AssertionError('Do not checkpoint execution')):
            done=self.flow().advance('How many orders?',state=review['state'],decision={'kind':'sql','proposal':review['proposal']})
        self.assertEqual(done['result']['status'],'answered')
        self.assertEqual(len(list(self.saver.list(self.saver.config()))),count)
        with self.records.connect() as conn:
            payload=''.join(str(row) for table in ('lg_checkpoints','lg_writes') for row in conn.execute('SELECT * FROM '+table))
        self.assertNotIn('PRIVATE_RESULT_SENTINEL',payload)

    def test_repeated_planning_segments_do_not_duplicate_path_or_budget(self):
        first=self.tables();second=self.sql(first)
        self.assertEqual(second['state']['node_path'].count('intent'),1)
        self.assertEqual(second['state']['node_path'].count('schema'),1)
        self.assertEqual(second['state']['budget_calls'],5)
        done=self.flow().advance('How many orders?',state=second['state'],decision={'kind':'sql','proposal':second['proposal']})
        self.assertEqual(done['result']['model_calls'],6)
        self.assertEqual(done['result']['queries'][0]['result']['rows'],[[5]])

    def test_owner_source_access_stamp_and_thread_cannot_be_swapped(self):
        outcome=self.tables()
        for owner,source,stamp in [('bob','sample','1:1'),('alice','other','1:1'),('alice','sample','changed')]:
            with self.assertRaises(PermissionError):JobCheckpointSaver(self.records,self.job['id'],owner,source,stamp)
        bad={**outcome['graph_checkpoint'],'thread_id':'another_query'}
        with self.assertRaises(PermissionError):self.saver.restore_state(bad)
        self.revoked=True
        with self.assertRaises(PermissionError):self.saver.get_tuple(self.saver.config())

    def test_native_reference_mismatch_and_review_tampering_fail_closed(self):
        outcome=self.sql();checkpoint=self.envelope(outcome)
        checkpoint['state']['candidate']['sql']='SELECT * FROM customers'
        with self.assertRaises(ValueError):self.flow().recover_review('How many orders?',checkpoint)
        bad=deepcopy(outcome['graph_checkpoint']);bad['checkpoint_id']='missing'
        with self.assertRaises(ValueError):self.saver.restore_state(bad)
        bad['version']=True
        with self.assertRaises(ValueError):self.saver.restore_state(bad)

    def test_deletion_and_expiry_remove_all_checkpoint_tables_and_deny_late_writes(self):
        self.tables();latest=self.saver.get_tuple(self.saver.config())
        self.records.delete_query(self.job['id'])
        with self.records.connect() as conn:
            for table in ('lg_jobs','lg_checkpoints','lg_writes'):self.assertEqual(conn.execute('SELECT COUNT(*) FROM '+table).fetchone()[0],0)
        with self.assertRaises(PermissionError):self.saver.put(latest.config,latest.checkpoint,latest.metadata,{})
        self.records.register({**self.job,'id':'expiring'})
        expiring=JobCheckpointSaver(self.records,'expiring','alice','sample','1:1')
        self.records.clock=lambda:10**12
        with self.assertRaises(PermissionError):expiring.get_tuple(expiring.config())
        self.records.maintenance()
        with self.records.connect() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM lg_jobs').fetchone()[0],0)

    def test_owner_history_deletion_cascades_native_storage(self):
        self.tables();self.records.delete_owner('alice')
        with self.records.connect() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM lg_checkpoints').fetchone()[0],0)

    def test_checkpoint_history_is_bounded_and_pruned_writes_do_not_accumulate(self):
        saver=self.make_saver(limit=4);self.saver=saver;self.sql()
        history=list(saver.list(saver.config()))
        self.assertEqual(len(history),4)
        self.assertEqual(len(list(saver.list(saver.config(),limit=1))),1)
        with self.records.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM lg_writes w LEFT JOIN lg_checkpoints c USING(job_id,checkpoint_ns,checkpoint_id) WHERE c.checkpoint_id IS NULL').fetchone()[0],0)

    def test_safe_serializer_has_no_pickle_and_rejects_execution_capabilities(self):
        serde=SafeGraphSerializer();value={'count':10**20,'amount':Decimal('123.4500'),'path':Overwrite(['intent'])}
        encoded=serde.dumps_typed(value);decoded=serde.loads_typed(encoded)
        self.assertEqual(decoded['amount'],value['amount']);self.assertEqual(decoded['count'],value['count'])
        self.assertEqual(decoded['path'].value,['intent'])
        with self.assertRaises(ValueError):serde.dumps_typed(Approval('PRIVATE_APPROVAL_CAPABILITY'))
        with self.assertRaises(ValueError):serde.loads_typed(('pickle',b'not allowed'))
        with self.assertRaises(ValueError):serde.dumps_typed('x'*2_000_001)

    def test_result_state_is_rejected_even_if_accidentally_supplied_to_saver(self):
        self.tables();latest=self.saver.get_tuple(self.saver.config());bad=deepcopy(latest.checkpoint)
        bad['channel_values']['rows']={'rows':[['private']]}
        with self.assertRaises(ValueError):self.saver.put(latest.config,bad,latest.metadata,{})
        with self.assertRaises(ValueError):self.saver.put_writes(latest.config,[('rows',{'rows':[['private']]})],'task')

    def test_failed_jobs_are_purged_and_late_writers_are_sealed(self):
        self.tables();latest=self.saver.get_tuple(self.saver.config())
        finish_storage(self.records,self.job['id'],purge=True)
        self.assertIsNone(self.saver.get_tuple(self.saver.config()))
        with self.assertRaises(PermissionError):self.saver.put(latest.config,latest.checkpoint,latest.metadata,{})
        # A new saver can read the closed thread, but cannot reopen it for writes.
        closed=self.make_saver()
        with self.assertRaises(PermissionError):closed.put(latest.config,latest.checkpoint,latest.metadata,{})

    def test_existing_native_payloads_are_sealed_when_encryption_is_enabled(self):
        outcome=self.tables();initialize_key(self.root/'key')
        cipher=LocalCipher(self.root/'key',True);encrypted=ReviewStore(self.records.filename,cipher=cipher)
        saver=self.make_saver(encrypted)
        self.assertEqual(saver.restore_state(outcome['graph_checkpoint'])['pause'],'tables')
        with encrypted.connect() as conn:
            for payload,metadata in conn.execute('SELECT payload,metadata FROM lg_checkpoints'):
                self.assertTrue(payload.startswith(PREFIX));self.assertTrue(metadata.startswith(PREFIX))
            for (payload,) in conn.execute('SELECT payload FROM lg_writes'):self.assertTrue(payload.startswith(PREFIX))
        initialize_key(self.root/'wrong')
        wrong=ReviewStore(self.records.filename,cipher=LocalCipher(self.root/'wrong',True))
        with self.assertRaises(ValueError):self.make_saver(wrong).get_tuple(saver.config())

    def test_legacy_review_without_native_reference_remains_recoverable(self):
        outcome=self.sql();checkpoint=self.envelope(outcome);checkpoint.pop('graph_checkpoint')
        restored=LangGraphWorkflow(self.database).recover_review('How many orders?',checkpoint)
        self.assertEqual(restored['kind'],'sql')

    def test_disabling_persistence_keeps_previous_review_behavior(self):
        manager=QueryJobs(lambda *args:LangGraphWorkflow(self.database,model_factory=lambda role:DeterministicModel(self)),self.records,graph_persistence=False)
        self.addCleanup(manager.close)
        key=manager.submit(QueryInput(question='How many orders?'),'alice','1:1')['id']
        import time
        for _ in range(300):
            job=manager.public(key)
            if job['status']=='awaiting_confirmation':break
            time.sleep(.01)
        self.assertEqual(job['status'],'awaiting_confirmation')
        self.assertNotIn('graph_checkpoint',self.records.progress(key))
        with self.records.connect() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM lg_checkpoints WHERE job_id=?',(key,)).fetchone()[0],0)

    def test_separate_queries_use_isolated_native_threads_even_for_same_owner(self):
        first=self.tables()
        other_job={**self.job,'id':'query_two'};self.records.register(other_job)
        other=JobCheckpointSaver(self.records,'query_two','alice','sample','1:1')
        second=self.flow(other).advance('How many orders?')
        self.assertEqual(first['graph_checkpoint']['thread_id'],'query_one')
        self.assertEqual(second['graph_checkpoint']['thread_id'],'query_two')
        with self.assertRaises(PermissionError):self.saver.restore_state(second['graph_checkpoint'])
        with self.records.connect() as conn:
            self.assertEqual({r[0] for r in conn.execute('SELECT DISTINCT job_id FROM lg_checkpoints')},{'query_one','query_two'})

    def test_blocked_real_graph_purges_sensitive_planning_state(self):
        from langgraph_impl.model_policy import EgressDenied
        class BlockedModel:
            def generate(self,*args):raise EgressDenied('Sensitive request blocked')
            def close(self):pass
        manager=QueryJobs(lambda *args:LangGraphWorkflow(self.database,model_factory=lambda role:BlockedModel()),self.records)
        self.addCleanup(manager.close)
        key=manager.submit(QueryInput(question='Find private@example.test'),'alice','1:1')['id']
        manager.pool.shutdown(wait=True)
        self.assertEqual(manager.public(key)['status'],'failed')
        self.assertNotIn('private@example.test',str(self.records.query(key)))
        with self.records.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM lg_checkpoints WHERE job_id=?',(key,)).fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM lg_writes WHERE job_id=?',(key,)).fetchone()[0],0)


if __name__=='__main__':unittest.main()
