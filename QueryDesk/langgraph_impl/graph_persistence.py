"""Native LangGraph checkpoints bound to QueryDesk ownership, expiry and encryption.

Only metadata/planning graphs use this saver. Execution capabilities and result
rows are never persisted through LangGraph or automatically replayed.
"""
from contextlib import contextmanager
from decimal import Decimal
import json

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP
from langgraph.types import Overwrite

from . import value_codec

MAX_PAYLOAD_BYTES=2_000_000


def _pack(value):
    if isinstance(value,Overwrite):return {'$querydesk_graph':'overwrite','value':_pack(value.value)}
    if isinstance(value,BaseException):return {'$querydesk_graph':'interrupted'}
    if isinstance(value,Decimal):return value_codec.encode(value)
    if value is None or type(value) in {str,int,float,bool}:return value
    if isinstance(value,(list,tuple)):return [_pack(item) for item in value]
    if isinstance(value,dict) and all(isinstance(key,str) for key in value):return {key:_pack(item) for key,item in value.items()}
    raise ValueError('Checkpoint contains an unsupported runtime object')


def _unpack(value):
    if isinstance(value,list):return [_unpack(item) for item in value]
    if isinstance(value,dict):
        if set(value)=={'$querydesk_graph','value'} and value['$querydesk_graph']=='overwrite':return Overwrite(_unpack(value['value']))
        if value=={'$querydesk_graph':'interrupted'}:return RuntimeError('Interrupted planning task')
        return {key:_unpack(item) for key,item in value.items()}
    return value


class SafeGraphSerializer:
    """Fixed JSON types; no pickle, dynamic imports or arbitrary deserialization."""
    def dumps_typed(self,value):
        raw=value_codec.dumps(_pack(value),separators=(',',':')).encode()
        if len(raw)>MAX_PAYLOAD_BYTES:raise ValueError('LangGraph checkpoint exceeds its payload limit')
        return 'querydesk-json-v1',raw

    def loads_typed(self,value):
        kind,raw=value
        if kind!='querydesk-json-v1' or len(raw)>MAX_PAYLOAD_BYTES:raise ValueError('Unsupported graph checkpoint format')
        return _unpack(value_codec.loads(raw.decode()))


def _aad(job,namespace,key,kind):return f'langgraph:{job}:{namespace}:{key}:{kind}'


def initialize_storage(conn,cipher=None):
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS lg_jobs(job_id TEXT PRIMARY KEY,closed INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS lg_checkpoints(job_id TEXT NOT NULL,checkpoint_ns TEXT NOT NULL,
            checkpoint_id TEXT NOT NULL,parent_id TEXT,payload TEXT NOT NULL,metadata TEXT NOT NULL,
            PRIMARY KEY(job_id,checkpoint_ns,checkpoint_id));
        CREATE TABLE IF NOT EXISTS lg_writes(job_id TEXT NOT NULL,checkpoint_ns TEXT NOT NULL,
            checkpoint_id TEXT NOT NULL,task_id TEXT NOT NULL,write_idx INTEGER NOT NULL,channel TEXT NOT NULL,
            payload TEXT NOT NULL,task_path TEXT NOT NULL,PRIMARY KEY(job_id,checkpoint_ns,checkpoint_id,task_id,write_idx));
    ''')
    if cipher and cipher.enabled:
        from .pii import PREFIX
        cursor=conn.execute('SELECT job_id,checkpoint_ns,checkpoint_id,payload,metadata FROM lg_checkpoints')
        while batch:=cursor.fetchmany(20):
            for job,ns,key,payload,metadata in batch:
                if not payload.startswith(PREFIX):payload=cipher.encrypt(payload,_aad(job,ns,key,'checkpoint'))
                if not metadata.startswith(PREFIX):metadata=cipher.encrypt(metadata,_aad(job,ns,key,'metadata'))
                conn.execute('UPDATE lg_checkpoints SET payload=?,metadata=? WHERE job_id=? AND checkpoint_ns=? AND checkpoint_id=?',(payload,metadata,job,ns,key))
        cursor=conn.execute('SELECT job_id,checkpoint_ns,checkpoint_id,task_id,write_idx,payload FROM lg_writes')
        while batch:=cursor.fetchmany(50):
            for job,ns,key,task,idx,payload in batch:
                if not payload.startswith(PREFIX):
                    payload=cipher.encrypt(payload,_aad(job,ns,key,f'write:{task}:{idx}'))
                    conn.execute('UPDATE lg_writes SET payload=? WHERE job_id=? AND checkpoint_ns=? AND checkpoint_id=? AND task_id=? AND write_idx=?',(payload,job,ns,key,task,idx))


def erase_storage(conn,keys):
    for table in ('lg_writes','lg_checkpoints','lg_jobs'):
        conn.executemany('DELETE FROM '+table+' WHERE job_id=?',[(key,) for key in keys])


def finish_storage(records,key,purge=False):
    """Seal finished jobs against late writes; purge failed/blocked planning data."""
    with records.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row=conn.execute('SELECT state FROM query_lifecycle WHERE id=?',(key,)).fetchone()
        if not row or row[0]!='live':return
        conn.execute('INSERT INTO lg_jobs VALUES(?,1) ON CONFLICT(job_id) DO UPDATE SET closed=1',(key,))
        if purge:
            conn.execute('DELETE FROM lg_writes WHERE job_id=?',(key,))
            conn.execute('DELETE FROM lg_checkpoints WHERE job_id=?',(key,))


def _metadata_only(values):
    if not isinstance(values,dict):return
    if 'question' in values and 'completed' in values:
        if values.get('rows') is not None or values.get('queries') or values.get('completed') in {'execution','response','sql_review'} or values.get('next_node')=='execution':
            raise ValueError('Execution state and result rows cannot enter LangGraph persistence')
        if (values.get('result') or {}).get('queries'):raise ValueError('Executed results cannot enter LangGraph persistence')
    if isinstance(values.get('__start__'),dict):_metadata_only(values['__start__'])


class JobCheckpointSaver(BaseCheckpointSaver):
    """Synchronous BaseCheckpointSaver implementation for one authorized job."""
    def __init__(self,records,job,owner,source,access_stamp,guard=lambda:None,limit=32):
        super().__init__(serde=SafeGraphSerializer())
        if type(limit) is not int or not 4<=limit<=128:raise ValueError('LangGraph checkpoint limit must be 4–128')
        self.records,self.job,self.owner,self.source,self.stamp,self.guard,self.limit=records,job,owner,source,access_stamp,guard,limit
        with self.connection() as conn:exists=conn.execute('SELECT 1 FROM lg_jobs WHERE job_id=?',(job,)).fetchone()
        if not exists:
            with self.connection(write=True) as conn:conn.execute('INSERT OR IGNORE INTO lg_jobs VALUES(?,0)',(job,))

    @contextmanager
    def connection(self,write=False):
        with self.records.connect() as conn:
            if write:conn.execute('BEGIN IMMEDIATE')
            self.guard()
            row=conn.execute('SELECT owner_id,source,access_stamp,state,expires FROM query_lifecycle WHERE id=?',(self.job,)).fetchone()
            if not row or row[:3]!=(self.owner,self.source,self.stamp) or row[3]!='live' or row[4]<=self.records.clock():
                raise PermissionError('Graph checkpoint is outside the live authorized query')
            if write:
                closed=conn.execute('SELECT closed FROM lg_jobs WHERE job_id=?',(self.job,)).fetchone()
                if closed and closed[0]:raise PermissionError('Finished graph checkpoint thread cannot be reopened')
            yield conn

    def scope(self,config):
        values=(config or {}).get('configurable',{})
        if values.get('thread_id')!=self.job or values.get('checkpoint_ns','')!='':
            raise PermissionError('Checkpoint thread is bound to its query owner and source')
        return values

    def config(self,key=None):
        values={'thread_id':self.job,'checkpoint_ns':''}
        if key is not None:values['checkpoint_id']=key
        return {'configurable':values}

    def seal(self,value,key,kind):
        _,raw=self.serde.dumps_typed(value);payload=raw.decode()
        cipher=self.records.cipher
        return cipher.encrypt(payload,_aad(self.job,'',key,kind)) if cipher and cipher.enabled else payload

    def open(self,payload,key,kind):
        from .pii import PREFIX
        if payload.startswith(PREFIX):
            if not self.records.cipher:raise ValueError('Graph checkpoint encryption key unavailable')
            payload=self.records.cipher.decrypt(payload,_aad(self.job,'',key,kind))
        if not isinstance(payload,str):raise ValueError('Invalid encrypted graph payload')
        return self.serde.loads_typed(('querydesk-json-v1',payload.encode()))

    def _tuple(self,conn,row):
        key,parent,payload,metadata=row
        writes=[]
        for task,idx,channel,value in conn.execute('SELECT task_id,write_idx,channel,payload FROM lg_writes WHERE job_id=? AND checkpoint_ns=? AND checkpoint_id=? ORDER BY task_id,write_idx',(self.job,'',key)):
            writes.append((task,channel,self.open(value,key,f'write:{task}:{idx}')))
        return CheckpointTuple(self.config(key),self.open(payload,key,'checkpoint'),self.open(metadata,key,'metadata'),self.config(parent) if parent else None,writes)

    def get_tuple(self,config):
        values=self.scope(config)
        with self.connection() as conn:
            if values.get('checkpoint_id'):
                row=conn.execute('SELECT checkpoint_id,parent_id,payload,metadata FROM lg_checkpoints WHERE job_id=? AND checkpoint_ns=? AND checkpoint_id=?',(self.job,'',values['checkpoint_id'])).fetchone()
            else:row=conn.execute('SELECT checkpoint_id,parent_id,payload,metadata FROM lg_checkpoints WHERE job_id=? AND checkpoint_ns=? ORDER BY checkpoint_id DESC LIMIT 1',(self.job,'')).fetchone()
            return self._tuple(conn,row) if row else None

    def list(self,config,*,filter=None,before=None,limit=None):
        self.scope(config or self.config())
        if before:self.scope(before)
        if limit is not None and limit<1:return
        count=min(limit or self.limit,self.limit)
        with self.connection() as conn:
            rows=conn.execute('SELECT checkpoint_id,parent_id,payload,metadata FROM lg_checkpoints WHERE job_id=? AND checkpoint_ns=? ORDER BY checkpoint_id DESC LIMIT ?',(self.job,'',self.limit)).fetchall()
            for row in rows:
                if before and row[0]>=before['configurable']['checkpoint_id']:continue
                item=self._tuple(conn,row)
                if filter and any(item.metadata.get(k)!=v for k,v in filter.items()):continue
                yield item
                count-=1
                if count==0:break

    def put(self,config,checkpoint,metadata,new_versions):
        values=self.scope(config);_metadata_only(checkpoint.get('channel_values',{}))
        key=checkpoint['id']
        payload=self.seal(checkpoint,key,'checkpoint');meta=self.seal(metadata,key,'metadata')
        with self.connection(write=True) as conn:
            conn.execute('INSERT OR REPLACE INTO lg_checkpoints VALUES(?,?,?,?,?,?)',(self.job,'',key,values.get('checkpoint_id'),payload,meta))
            stale=conn.execute('SELECT checkpoint_id FROM lg_checkpoints WHERE job_id=? ORDER BY checkpoint_id DESC LIMIT -1 OFFSET ?',(self.job,self.limit)).fetchall()
            for (old,) in stale:
                conn.execute('DELETE FROM lg_checkpoints WHERE job_id=? AND checkpoint_id=?',(self.job,old))
                conn.execute('DELETE FROM lg_writes WHERE job_id=? AND checkpoint_id=?',(self.job,old))
        return self.config(key)

    def put_writes(self,config,writes,task_id,task_path=''):
        values=self.scope(config);key=values['checkpoint_id']
        with self.connection(write=True) as conn:
            if not conn.execute('SELECT 1 FROM lg_checkpoints WHERE job_id=? AND checkpoint_id=?',(self.job,key)).fetchone():return
            for index,(channel,value) in enumerate(writes):
                if (channel=='rows' and value is not None) or (channel=='queries' and value):raise ValueError('Result data cannot enter graph checkpoints')
                if channel=='__start__':_metadata_only(value)
                idx=WRITES_IDX_MAP.get(channel,index)
                payload=self.seal(value,key,f'write:{task_id}:{idx}')
                command='INSERT OR REPLACE' if idx<0 else 'INSERT OR IGNORE'
                conn.execute(command+' INTO lg_writes VALUES(?,?,?,?,?,?,?,?)',(self.job,'',key,task_id,idx,channel,payload,task_path))

    def delete_thread(self,thread_id):
        self.scope({'configurable':{'thread_id':thread_id}})
        with self.connection(write=True) as conn:
            conn.execute('DELETE FROM lg_writes WHERE job_id=?',(self.job,))
            conn.execute('DELETE FROM lg_checkpoints WHERE job_id=?',(self.job,))

    def reference(self):
        item=self.get_tuple(self.config())
        if not item:raise ValueError('Native LangGraph checkpoint was not saved')
        return {'version':1,**item.config['configurable']}

    def restore_state(self,reference):
        if set(reference)!={'version','thread_id','checkpoint_ns','checkpoint_id'} or type(reference['version']) is not int or reference['version']!=1:
            raise ValueError('Unsupported graph checkpoint reference')
        item=self.get_tuple({'configurable':{k:reference[k] for k in ('thread_id','checkpoint_ns','checkpoint_id')}})
        if not item:raise ValueError('Native graph checkpoint is missing or expired')
        values=item.checkpoint.get('channel_values',{});_metadata_only(values)
        from .workflow import GraphState
        return {key:value for key,value in values.items() if key in GraphState.__annotations__}
