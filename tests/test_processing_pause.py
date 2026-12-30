import importlib.util, sqlite3, tempfile, threading, urllib.request, urllib.parse, time
from contextlib import closing
from pathlib import Path
root=Path(__file__).resolve().parent.parent
spec=importlib.util.spec_from_file_location('pause_test',root/'app/server.py');app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
with tempfile.TemporaryDirectory() as td:
 base=Path(td);db=base/'test.db'
 with closing(sqlite3.connect(db)) as c, c:
  c.executescript((root/'db/schema_audio_v1.sql').read_text())
  for fid in [1,2,3]:
   path=base/f'{fid}.pdf';path.write_bytes(bytes([fid]));c.execute('insert into files(id,path,filename,media_type,sha256,size_bytes,registered_utc) values(?,?,?,?,?,?,?)',(fid,str(path),path.name,'pdf',str(fid)*64,1,'now'))
 app.DB=db;app.PROCESSING_LOCK=app.ProcessingGate();gate=app.PROCESSING_LOCK
 batch,queued=app.enqueue_batch(db,[1,2],base,{'pdf'},{'pdf_model':'test'})
 server=app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler);web=threading.Thread(target=server.serve_forever,daemon=True);web.start();url=f'http://127.0.0.1:{server.server_port}'
 started=threading.Event();finish=threading.Event();second=threading.Event();single=threading.Event();state_lock=threading.Lock();state={'inside':0,'max':0,'calls':[],'order':[]}
 def dispatch(job,settings):
  with state_lock:state['inside']+=1;state['max']=max(state['max'],state['inside']);state['calls'].append(job['file_id']);state['order'].append(('batch',job['file_id']))
  try:
   with closing(sqlite3.connect(db)) as c, c:c.execute("update processing_runs set status='running' where id=?",(job['run_id'],))
   if job['file_id']==1:started.set();assert finish.wait(5)
   else:second.set()
   with closing(sqlite3.connect(db)) as c, c:c.execute("update processing_runs set status='completed',finished_utc='now' where id=?",(job['run_id'],))
  finally:
   with state_lock:state['inside']-=1
 def post(path):
  with urllib.request.urlopen(url+path,data=b'',timeout=5) as r:return r.read().decode()
 def get(path):
  with urllib.request.urlopen(url+path,timeout=5) as r:return r.read().decode()
 worker=threading.Thread(target=app.run_batch,args=(db,batch,dispatch,gate),daemon=True)
 try:
  worker.start();assert started.wait(5)
  page=post('/pause-processing');assert 'Pause requested' in page and gate.snapshot()==(True,True)
  # Duplicate requests are safe, and nothing after the current job starts.
  page=post('/pause-processing');assert 'Pause requested' in page
  def one():
   with state_lock:state['inside']+=1;state['max']=max(state['max'],state['inside']);state['order'].append(('single',0))
   single.set()
   with state_lock:state['inside']-=1
  individual=threading.Thread(target=app.run_serial_job,args=(one,),daemon=True);individual.start()
  finish.set()
  for _ in range(100):
   if gate.snapshot()==(True,False):break
   time.sleep(.01)
  assert gate.snapshot()==(True,False)
  assert not second.wait(.15) and not single.wait(.15)
  with closing(sqlite3.connect(db)) as c, c:
   assert c.execute('select status from processing_runs where id=?',(queued[0]['run_id'],)).fetchone()[0]=='completed'
   assert c.execute('select status from processing_runs where id=?',(queued[1]['run_id'],)).fetchone()[0]=='queued'
  assert 'Processing paused' in get('/processing') and 'Processing paused' in get('/batch-status?id='+str(batch))
  post('/resume-processing');assert second.wait(5) and single.wait(5)
  worker.join(5);individual.join(5);assert not worker.is_alive() and not individual.is_alive()
  with closing(sqlite3.connect(db)) as c, c:
   assert c.execute('select status from interface_batches where id=?',(batch,)).fetchone()[0]=='completed'
   assert c.execute('select count(*) from processing_runs where status != "completed"').fetchone()[0]==0
  assert state['calls']==[1,2] and state['max']==1,state
  assert state['order']==[('batch',1),('batch',2),('single',0)],state
  # Pause while idle prevents the first job of a newly queued batch from starting.
  post('/pause-processing');other,rows=app.enqueue_batch(db,[3],base,{'pdf'},{'pdf_model':'test'})
  third_started=threading.Event()
  def third(job,settings):
   third_started.set()
   with closing(sqlite3.connect(db)) as c, c:c.execute("update processing_runs set status='completed' where id=?",(job['run_id'],))
  other_thread=threading.Thread(target=app.run_batch,args=(db,other,third,gate),daemon=True);other_thread.start()
  assert not third_started.wait(.2)
  with closing(sqlite3.connect(db)) as c, c:assert c.execute('select status from interface_batches where id=?',(other,)).fetchone()[0]=='queued'
  post('/resume-processing');assert third_started.wait(5);other_thread.join(5);assert not other_thread.is_alive()
  # An exception releases the gate so a later job can proceed.
  def raises():raise RuntimeError('test')
  try:app.run_serial_job(raises)
  except RuntimeError:pass
  else:raise AssertionError('Expected exception')
  assert gate.snapshot()==(False,False)
  after=threading.Event();next_thread=threading.Thread(target=app.run_serial_job,args=(after.set,),daemon=True);next_thread.start();assert after.wait(5);next_thread.join(5)
  # Resuming before the active job ends cancels the pause request safely.
  gate2=app.ProcessingGate();inside=threading.Event();allow=threading.Event();after_resume=threading.Event()
  def active_job():
   with gate2:inside.set();assert allow.wait(5)
  def next_job():
   with gate2:after_resume.set()
  first_thread=threading.Thread(target=active_job,daemon=True);second_thread=threading.Thread(target=next_job,daemon=True)
  first_thread.start();assert inside.wait(5);gate2.pause();second_thread.start();gate2.resume()
  assert not after_resume.wait(.15);allow.set();assert after_resume.wait(5)
  first_thread.join(5);second_thread.join(5)
  print('PASS: active job finishes before pause; queued jobs wait; batch order preserved; resume, cancel pause, idle pause and error release work')
 finally:
  finish.set();gate.resume();server.shutdown();server.server_close();web.join();worker.join(5)
