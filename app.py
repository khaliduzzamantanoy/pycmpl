# app.py
from flask import Flask, request, jsonify, render_template_string
import subprocess
import tempfile
import os
import uuid
import threading
import time
import queue
from datetime import datetime, timedelta
import sys
import signal

# --- optional limits (Linux/macOS) ---
try:
    import resource
    HAS_RESOURCE = True
except Exception:
    HAS_RESOURCE = False

def which(cmd):
    from shutil import which as _which
    return _which(cmd)

app = Flask(__name__)

# ------------ Queue & workers ------------
EXECUTOR_WORKERS = 8
MAX_QUEUE = 200
job_queue = queue.Queue()
active_jobs = {}
completed_jobs = {}  # Store results for polling
started_at = time.time()

stats = {
    'total_compilations': 0,
    'successful_compilations': 0,
    'failed_compilations': 0,
    'with_warnings': 0,
    'active_users': 0
}

# ------------ Limits ------------
class Limits:
    COMPILE_CPU_SECS = 12
    COMPILE_FSIZE = 64 * 1024 * 1024
    COMPILE_NOFILE = 256
    COMPILE_PROCS = 64

    RUN_CPU_SECS = 4
    RUN_WALL_SECS = 4
    RUN_MEM_BYTES = 256 * 1024 * 1024
    RUN_FSIZE = 16 * 1024 * 1024
    RUN_NOFILE = 64
    RUN_PROCS = 0  # disallow fork

def set_limits_compile():
    if not HAS_RESOURCE: return
    resource.setrlimit(resource.RLIMIT_CPU, (Limits.COMPILE_CPU_SECS, Limits.COMPILE_CPU_SECS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (Limits.COMPILE_FSIZE, Limits.COMPILE_FSIZE))
    resource.setrlimit(resource.RLIMIT_NOFILE, (Limits.COMPILE_NOFILE, Limits.COMPILE_NOFILE))
    resource.setrlimit(resource.RLIMIT_NPROC, (Limits.COMPILE_PROCS, Limits.COMPILE_PROCS))

def set_limits_run():
    if not HAS_RESOURCE: return
    resource.setrlimit(resource.RLIMIT_CPU, (Limits.RUN_CPU_SECS, Limits.RUN_CPU_SECS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (Limits.RUN_FSIZE, Limits.RUN_FSIZE))
    resource.setrlimit(resource.RLIMIT_NOFILE, (Limits.RUN_NOFILE, Limits.RUN_NOFILE))
    resource.setrlimit(resource.RLIMIT_NPROC, (Limits.RUN_PROCS, Limits.RUN_PROCS))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (Limits.RUN_MEM_BYTES, Limits.RUN_MEM_BYTES))
    except Exception:
        pass

def run_cmd(argv, cwd=None, input_data=None, timeout=None, preexec=None):
    start = time.time()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE if input_data is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=preexec,
            start_new_session=True  # own process group
        )
        try:
            out, err = proc.communicate(input=input_data, timeout=timeout)
            rc = proc.returncode
            elapsed = int((time.time() - start) * 1000)
            sig = -rc if rc < 0 else 0
            return rc, sig, out, err, elapsed, False
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            out, err = proc.communicate()
            elapsed = int((time.time() - start) * 1000)
            return 124, 9, out or "", (err or "") + "\n[timeout]", elapsed, True
    except FileNotFoundError as e:
        # e.g., gcc not found
        return 127, 0, "", str(e), int((time.time() - start) * 1000), False

def compile_and_run(code: str, stdin_text: str, c_standard: str, opt_level: str):
    with tempfile.TemporaryDirectory(prefix="cjob_") as td:
        src = os.path.join(td, f"main_{uuid.uuid4().hex[:8]}.c")
        exe = os.path.join(td, "a.out")
        with open(src, "w") as f:
            f.write(code)

        stdflag = {
            'c99': '-std=c99',
            'c11': '-std=c11',
            'c17': '-std=c17',
            'gnu17': '-std=gnu17'
        }.get(c_standard, '-std=c17')

        gcc_cmd = [
            'gcc', stdflag, opt_level, '-pipe',
            '-Wall', '-Wextra', '-Wformat=2', '-Wshadow', '-Wconversion',
            '-Wnull-dereference', '-Wdouble-promotion',
            '-fno-common', '-fno-plt',
            src, '-o', exe, '-lm'  # link libm for math-heavy code
        ]

        c_rc, c_sig, c_out, c_err, c_ms, c_to = run_cmd(
            gcc_cmd, cwd=td, input_data=None,
            timeout=Limits.COMPILE_CPU_SECS + 3,
            preexec=set_limits_compile if HAS_RESOURCE else None
        )

        result = {
            'success': False,
            'warnings': '',
            'compile_time_ms': c_ms,
            'compile_stderr': '',
            'run_time_ms': 0,
            'stdout': '',
            'stderr': '',
            'exit_code': None,
            'signal': None,
            'runtime_error': ''
        }

        if c_rc != 0:
            if c_rc == 127 and "No such file or directory" in (c_err or "") and "gcc" in (c_err or ""):
                result['compile_stderr'] = "gcc not found. Please install a C compiler (e.g., build-essential / Xcode / Homebrew gcc)."
            else:
                result['compile_stderr'] = (c_err or "Unknown compilation error").strip()
            return result

        # GCC puts warnings on stderr even when compilation succeeds
        result['warnings'] = (c_err or "").strip()

        # Run the program
        r_rc, r_sig, r_out, r_err, r_ms, r_to = run_cmd(
            [exe],
            cwd=td,
            input_data=stdin_text if stdin_text else None,
            timeout=Limits.RUN_WALL_SECS,
            preexec=set_limits_run if HAS_RESOURCE else None
        )

        result['run_time_ms'] = r_ms
        result['stdout'] = r_out
        result['stderr'] = r_err
        result['exit_code'] = r_rc
        result['signal'] = r_sig

        if r_to:
            result['runtime_error'] = f"Program execution timed out after {Limits.RUN_WALL_SECS}s"
        elif r_rc != 0:
            # show common failure reasons
            if r_rc < 0:
                result['runtime_error'] = f"Terminated by signal {-r_rc}"
            else:
                result['runtime_error'] = f"Exited with status {r_rc}"

        result['success'] = (r_rc == 0 and not r_to)
        return result

# -------------- Workers --------------
def worker():
    while True:
        job = job_queue.get()
        if job is None:
            break
        try:
            cid = job['compilation_id']
            res = compile_and_run(job['code'], job.get('stdin',''), job.get('c_standard','c17'), job.get('opt_level','-O2'))
            stats['total_compilations'] += 1
            if res['success']:
                stats['successful_compilations'] += 1
            else:
                stats['failed_compilations'] += 1
            if res.get('warnings'):
                stats['with_warnings'] += 1

            active_jobs.pop(cid, None)
            
            # Store result for polling
            payload = {
                'compilation_id': cid,
                'success': res['success'],
                'warnings': res.get('warnings',''),
                'compile_time_ms': res.get('compile_time_ms', 0),
                'compile_stderr': res.get('compile_stderr',''),
                'run_time_ms': res.get('run_time_ms', 0),
                'stdout': res.get('stdout',''),
                'stderr': res.get('stderr',''),
                'exit_code': res.get('exit_code'),
                'signal': res.get('signal'),
                'runtime_error': res.get('runtime_error',''),
                'output': res.get('compile_stderr','') if not res['success'] else (res.get('stdout','') or ''),
                'completed_at': time.time()
            }
            completed_jobs[cid] = payload
            
        except Exception as e:
            completed_jobs[job.get('compilation_id','')] = {
                'compilation_id': job.get('compilation_id',''),
                'success': False,
                'compile_time_ms': 0,
                'compile_stderr': f'Internal error: {e}',
                'output': f'Internal error: {e}',
                'completed_at': time.time()
            }
        finally:
            job_queue.task_done()

for _ in range(EXECUTOR_WORKERS):
    t = threading.Thread(target=worker, daemon=True)
    t.start()

# -------------- UI --------------
HTML = r'''
<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Online C Compiler</title>
<style>
*{box-sizing:border-box} body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial;background:linear-gradient(135deg,#667eea 0%,#764ba2 100%);min-height:100vh;padding:20px}
.container{max-width:1200px;margin:0 auto;background:#fff;border-radius:16px;box-shadow:0 20px 40px rgba(0,0,0,.1);overflow:hidden}
.header{background:linear-gradient(135deg,#4facfe 0%,#00f2fe 100%);color:#fff;padding:20px;text-align:center}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;background:#f8f9fa;padding:15px;border-bottom:1px solid #e9ecef}
.stat-item{text-align:center;padding:8px 0}.stat-number{font-size:22px;font-weight:800;color:#4facfe}
.main{display:grid;grid-template-columns:1fr 1fr;gap:20px;padding:20px}
.section-title{font-size:16px;font-weight:700;margin-bottom:10px;color:#333}
#code{width:100%;height:380px;border:2px solid #e9ecef;border-radius:10px;padding:12px;font-family:ui-monospace,Menlo,Consolas,monospace;background:#fbfcfd}
#stdin{width:100%;height:120px;border:2px solid #e9ecef;border-radius:10px;padding:10px;font-family:ui-monospace,Menlo,Consolas,monospace;background:#fbfcfd}
.controls{margin:12px 0;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.select,.input{border:1px solid #dee2e6;border-radius:8px;padding:8px 10px}
.btn{background:linear-gradient(135deg,#667eea 0%,#764ba2 100%);color:#fff;border:none;padding:10px 18px;border-radius:999px;cursor:pointer;font-size:15px;font-weight:700}
.btn:disabled{background:#adb5bd;cursor:not-allowed}
.status{padding:6px 10px;border-radius:999px;font-weight:700;font-size:12px}
.status.idle{background:#e9ecef;color:#495057}
.status.compiling{background:#fff3cd;color:#664d03}
.status.success{background:#d1e7dd;color:#0f5132}
.status.warn{background:#ffe69c;color:#664d03}
.status.error{background:#f8d7da;color:#842029}
.output{background:#0d1117;color:#e6edf3;padding:12px;border-radius:10px;height:480px;overflow-y:auto;white-space:pre-wrap;border:2px solid #161b22;font-family:ui-monospace,Menlo,Consolas,monospace}
.small{font-size:12px;color:#666}
.examples{margin-top:12px}.example{background:#f1f3f5;border:1px solid #dee2e6;padding:6px 10px;margin:4px;border-radius:8px;cursor:pointer;font-size:12px}
@media(max-width:900px){.main{grid-template-columns:1fr}.stats{grid-template-columns:repeat(2,1fr)}}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>🚀 Online C Compiler</h1>
    <p class="small">Compile & run C programs with live feedback</p>
  </div>

  <div class="stats">
    <div class="stat-item"><div class="stat-number" id="total">0</div><div>Total Compilations</div></div>
    <div class="stat-item"><div class="stat-number" id="rate">0%</div><div>Success Rate</div></div>
    <div class="stat-item"><div class="stat-number" id="warn">0</div><div>With Warnings</div></div>
    <div class="stat-item"><div class="stat-number" id="queue">0</div><div>Queue Length</div></div>
  </div>

  <div class="main">
    <div>
      <div class="section-title">📝 Code Editor</div>
      <textarea id="code">#include &lt;stdio.h&gt;

int main(void){
    printf("Hello, World!\\n");
    return 0;
}</textarea>

      <div class="controls">
        <button class="btn" id="run" onclick="compileRun()">Compile & Run</button>
        <select class="select" id="cstd">
          <option value="c17" selected>C17</option>
          <option value="c11">C11</option>
          <option value="c99">C99</option>
          <option value="gnu17">GNU17</option>
        </select>
        <select class="select" id="opt">
          <option value="-O0">-O0</option>
          <option value="-O1">-O1</option>
          <option value="-O2" selected>-O2</option>
          <option value="-O3">-O3</option>
        </select>
        <span id="status" class="status idle">Ready</span>
      </div>

      <div class="section-title">📥 Program Input (stdin)</div>
      <textarea id="stdin" placeholder="Optional input for your program"></textarea>

      <div class="examples">
        <div class="section-title">📚 Examples</div>
        <button class="example" onclick="ex('pal')">Palindrome (stack)</button>
        <button class="example" onclick="ex('scanf')">scanf + stdin</button>
      </div>
    </div>

    <div>
      <div class="section-title">💻 Output</div>
      <div class="output" id="out">Compilation output will appear here...</div>
    </div>
  </div>
</div>

<script>
let currentId = null;
let pollInterval = null;

function setStatus(kind, text){
  const el = document.getElementById('status');
  el.className = 'status ' + kind;
  el.textContent = text;
}

function setOut(text){ 
  document.getElementById('out').textContent = text; 
}

function updStats(s){
  document.getElementById('total').textContent = s.total_compilations;
  const rate = s.total_compilations ? Math.round(100 * s.successful_compilations / s.total_compilations) : 0;
  document.getElementById('rate').textContent = rate + '%';
  document.getElementById('warn').textContent = s.with_warnings || 0;
  document.getElementById('queue').textContent = s.queue_length || 0;
}

function ex(name){
  if(name==='pal'){
    document.getElementById('code').value =
`#include <stdio.h>
#include <stdlib.h>
#include <ctype.h>
#include <string.h>

typedef struct Node { char data; struct Node* next; } Node;
typedef struct { Node* top; } Stack;

void init(Stack* s){ s->top=NULL; }
int isEmpty(Stack* s){ return s->top==NULL; }
void push(Stack* s, char ch){
  Node* n=(Node*)malloc(sizeof(Node)); if(!n){perror("malloc"); exit(1);}
  n->data=ch; n->next=s->top; s->top=n;
}
char pop(Stack* s){
  if(isEmpty(s)) return '\\0'; Node* t=s->top; char c=t->data; s->top=t->next; free(t); return c;
}
void normalize(const char* src, char* dst){
  size_t j=0; for(size_t i=0; src[i]; ++i){ if(isalnum((unsigned char)src[i])) dst[j++]=(char)tolower((unsigned char)src[i]); } dst[j]='\\0';
}
int isPalindrome(const char* str){
  char norm[1024]; normalize(str, norm);
  Stack s; init(&s);
  for(size_t i=0; norm[i]; ++i) push(&s, norm[i]);
  for(size_t i=0; norm[i]; ++i) if(norm[i]!=pop(&s)) return 0;
  return 1;
}
int main(void){
  char input[1024]; printf("Enter a string: ");
  if(!fgets(input,sizeof(input),stdin)){ printf("Input error\\n"); return 1; }
  size_t len=strlen(input); if(len&&input[len-1]=='\\n') input[len-1]='\\0';
  char norm[1024]; normalize(input,norm);
  printf("Normalized: %s\\nReversed: ", norm);
  Stack s; init(&s); for(size_t i=0; norm[i]; ++i) push(&s,norm[i]); while(!isEmpty(&s)) putchar(pop(&s)); putchar('\\n');
  printf("Result: %s\\n", isPalindrome(input)? "PALINDROME":"NOT a palindrome");
  return 0;
}`;
    document.getElementById('stdin').value = 'A man a plan a canal Panama';
  } else if(name==='scanf'){
    document.getElementById('code').value =
`#include <stdio.h>
int main(void){
  int n; if(scanf("%d",&n)!=1){ fprintf(stderr,"bad input\\n"); return 1; }
  printf("n*2 = %d\\n", n*2);
  return 0;
}`;
    document.getElementById('stdin').value = '21';
  }
}

async function fetchStats() {
  try {
    const resp = await fetch('/api/stats');
    const data = await resp.json();
    updStats(data);
  } catch(e) {
    console.log('Stats fetch failed:', e);
  }
}

async function pollResult(compId) {
  try {
    const resp = await fetch(`/api/result/${compId}`);
    const data = await resp.json();
    
    if (data.status === 'completed') {
      clearInterval(pollInterval);
      handleResult(data.result);
      document.getElementById('run').disabled = false;
    } else if (data.status === 'not_found') {
      clearInterval(pollInterval);
      setOut('❌ Compilation job not found or expired');
      setStatus('error', 'Job Not Found');
      document.getElementById('run').disabled = false;
    }
    // If status is 'pending', keep polling
  } catch(e) {
    clearInterval(pollInterval);
    setOut('❌ Network error while checking results');
    setStatus('error', 'Network Error');
    document.getElementById('run').disabled = false;
  }
}

function handleResult(d) {
  let text = `⏱ Compile time: ${d.compile_time_ms ?? 0} ms\\n`;
  if(d.warnings){ text += `\\n⚠️ Warnings:\\n${d.warnings}\\n`; }
  if(!d.success){
    const err = (typeof d.compile_stderr === 'string' && d.compile_stderr.length)
      ? d.compile_stderr
      : ((typeof d.output === 'string' && d.output.length) ? d.output : 'Unknown compilation error');
    text += `\\n❌ Compilation Failed:\\n${err}\\n`;
    setStatus('error','Compilation Failed');
  } else {
    text += `\\n✅ Compilation Successful`;
    text += `\\n⏱ Run time: ${d.run_time_ms ?? 0} ms`;
    text += `\\n🔚 Exit: code=${d.exit_code} signal=${d.signal}\\n`;
    if(d.runtime_error){ text += `\\n💥 Runtime Error: ${d.runtime_error}\\n`; }
    text += `\\n— stdout —\\n${d.stdout || ''}`;
    if(d.stderr){ text += `\\n— stderr —\\n${d.stderr}`; }
    setStatus(d.warnings ? 'warn' : 'success', d.warnings ? 'Compiled with warnings' : 'Compilation Successful');
  }
  setOut(text.trim());
}

async function compileRun(){
  const code = document.getElementById('code').value.trim();
  if(!code){ setOut('Error: Please paste some C code.'); return; }
  
  currentId = Date.now().toString() + Math.random().toString(36).substr(2, 9);
  setStatus('compiling','Compiling…');
  setOut('🔄 Compiling your code...');
  document.getElementById('run').disabled = true;
  
  try {
    const resp = await fetch('/api/compile', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        compilation_id: currentId,
        code,
        stdin: document.getElementById('stdin').value,
        c_standard: document.getElementById('cstd').value,
        opt_level: document.getElementById('opt').value
      })
    });
    
    const result = await resp.json();
    if (result.queued) {
      // Start polling for result
      pollInterval = setInterval(() => pollResult(currentId), 500);
    } else {
      setOut('❌ ' + (result.error || 'Failed to queue compilation'));
      setStatus('error', 'Queue Error');
      document.getElementById('run').disabled = false;
    }
  } catch(e) {
    setOut('❌ Network error: ' + e.message);
    setStatus('error', 'Network Error');
    document.getElementById('run').disabled = false;
  }
}

// Load stats on page load
fetchStats();
// Refresh stats every 5 seconds
setInterval(fetchStats, 5000);
</script>
</body>
</html>
'''

@app.route('/')
def index():
    return render_template_string(HTML)

@app.route('/health')
def health():
    return jsonify({
        'status': 'ok',
        'uptime_secs': int(time.time() - started_at),
        'workers': EXECUTOR_WORKERS,
        'queue_length': job_queue.qsize(),
        'active_jobs': len(active_jobs),
        'gcc_present': bool(which('gcc')),
        'limits': {
            'compile_cpu_secs': Limits.COMPILE_CPU_SECS,
            'run_cpu_secs': Limits.RUN_CPU_SECS,
            'run_wall_secs': Limits.RUN_WALL_SECS,
            'run_mem_bytes': Limits.RUN_MEM_BYTES
        },
        'stats': stats
    })

@app.route('/api/stats')
def api_stats():
    s = stats.copy()
    s['queue_length'] = job_queue.qsize()
    return jsonify(s)

@app.route('/api/compile', methods=['POST'])
def api_compile():
    data = request.get_json()
    
    if job_queue.qsize() >= MAX_QUEUE:
        return jsonify({
            'queued': False,
            'error': 'Server busy. Please try again shortly.'
        })

    code = data.get('code','')
    if not code.strip():
        return jsonify({
            'queued': False,
            'error': 'No code provided.'
        })

    cid = data.get('compilation_id', str(uuid.uuid4()))
    job = {
        'compilation_id': cid,
        'code': code,
        'stdin': data.get('stdin',''),
        'c_standard': data.get('c_standard','c17'),
        'opt_level': data.get('opt_level','-O2')
    }
    active_jobs[cid] = {'t': datetime.utcnow()}
    stats['active_users'] = len(active_jobs)
    job_queue.put(job)
    
    return jsonify({'queued': True, 'compilation_id': cid})

@app.route('/api/result/<compilation_id>')
def api_result(compilation_id):
    if compilation_id in completed_jobs:
        result = completed_jobs.pop(compilation_id)  # Remove after serving
        return jsonify({
            'status': 'completed',
            'result': result
        })
    elif compilation_id in active_jobs:
        return jsonify({
            'status': 'pending'
        })
    else:
        return jsonify({
            'status': 'not_found'
        })

def cleanup():
    while True:
        now = datetime.utcnow()
        # Clean up old active jobs
        for cid, m in list(active_jobs.items()):
            if (now - m['t']) > timedelta(seconds=90):
                active_jobs.pop(cid, None)
        
        # Clean up old completed jobs (older than 5 minutes)
        cutoff = time.time() - 300
        for cid, result in list(completed_jobs.items()):
            if result.get('completed_at', 0) < cutoff:
                completed_jobs.pop(cid, None)
        
        stats['active_users'] = len(active_jobs)
        time.sleep(30)

threading.Thread(target=cleanup, daemon=True).start()

if __name__ == '__main__':
    print("🚀 Starting Flask C Compiler Server at http://localhost:5791")
    print("📊 Health: http://localhost:5791/health")
    app.run(host='0.0.0.0', port=5791, debug=False, threaded=True)
