# -*- coding: utf-8 -*-
"""
音乐去重 + 元数据补全 Web 后端
Flask + Flask-SocketIO，供前端通过 REST + WebSocket 交互。
"""
import os, sys, json, threading, time, traceback
from pathlib import Path
from flask import Flask, request, jsonify, send_file, Response
from flask_socketio import SocketIO

sys.path.insert(0, str(Path(__file__).parent))
from engine import DedupEngine, find_ffmpeg, find_fpcalc, HAS_FFMPEG, HAS_FPCALC

app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'music-dedup-secret')
app.config['MAX_CONTENT_LENGTH'] = None
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

# ---- 全局引擎（按 SID 隔离可后续扩展，当前单用户本地部署）----
ENGINE = DedupEngine(music_dir=os.environ.get('MUSIC_DIR', ''))
SCAN_THREAD = None
SCAN_LOCK = threading.Lock()

def push_progress(p, msg):
    try: socketio.emit('progress', {'p': p, 'msg': msg})
    except Exception: pass

def push_done(payload):
    try: socketio.emit('done', payload)
    except Exception: pass

def push_log(line):
    try: socketio.emit('log', {'line': line})
    except Exception: pass

# ---------- REST ----------
@app.route('/')
def index():
    from flask import render_template
    return render_template('index.html')

@app.route('/api/env')
def api_env():
    return jsonify(dict(
        ffmeg=bool(HAS_FFMPEG), fpcalc=bool(HAS_FPCALC),
        music_dir=str(ENGINE.music_dir) if ENGINE.music_dir else '',
        version='6.7-web'))

@app.route('/api/scan', methods=['POST'])
def api_scan():
    global SCAN_THREAD
    with SCAN_LOCK:
        if SCAN_THREAD and SCAN_THREAD.is_alive():
            return jsonify({'ok': False, 'msg': '已有扫描任务在运行'})
        data = request.get_json(force=True, silent=True) or {}
        mode = data.get('mode', 'filename')
        use_ai = bool(data.get('use_ai'))
        folder = data.get('folder') or (str(ENGINE.music_dir) if ENGINE.music_dir else None)
        if not folder or not Path(folder).exists():
            return jsonify({'ok': False, 'msg': '音乐目录不存在，请在启动参数或环境变量 MUSIC_DIR 中配置'})
        folder = str(Path(folder).resolve())
        def worker():
            try:
                ENGINE.run(folder, mode, use_ai=use_ai, cb=push_progress)
                groups = ENGINE.groups_to_json()
                push_done({'groups': groups,
                           'auto_checked': list(getattr(ENGINE, 'auto_checked', []) or []),
                           'music_dir': folder})
            except Exception as e:
                tb = traceback.format_exc()
                print(f"[run] 异常: {e}\n{tb}", file=sys.stderr)
                push_progress(1.0, f"❌ 扫描失败: {e}")
        SCAN_THREAD = threading.Thread(target=worker, daemon=True)
        SCAN_THREAD.start()
        return jsonify({'ok': True, 'msg': '扫描已启动', 'folder': folder})

@app.route('/api/groups')
def api_groups():
    return jsonify({'groups': ENGINE.groups_to_json()})

@app.route('/api/files')
def api_files():
    path = request.args.get('path', '')
    info = ENGINE.file_info_to_json(Path(path)) if path else None
    return jsonify({'info': info})

@app.route('/api/audio')
def api_audio():
    path = request.args.get('path', '')
    if not path: return jsonify({'ok': False}), 400
    p = Path(path)
    if not p.exists(): return jsonify({'ok': False, 'msg': '文件不存在'}), 404
    start = int(request.args.get('start', 0) or 0)
    end = request.args.get('end')
    end = int(end) if end else None
    try:
        mime, data = ENGINE.get_audio_bytes(p, start=start, end=end)
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)}), 500
    return Response(data, mimetype=mime)

@app.route('/api/delete', methods=['POST'])
def api_delete():
    data = request.get_json(force=True, silent=True) or {}
    paths = data.get('paths', [])
    if not paths: return jsonify({'ok': False, 'msg': '未提供路径'})
    from send2trash import send2trash
    ok, errs = 0, []
    for p in paths:
        try:
            send2trash(p); ok += 1
            pp = Path(p).resolve()
            ENGINE.file_infos.pop(pp, None)
        except Exception as e: errs.append(f"{Path(p).name}: {e}")
    # 重建分组（移除已删文件）
    ENGINE.final_groups = [g for g in ENGINE.final_groups if len([p for p in g if Path(str(p)).exists()]) > 1]
    return jsonify({'ok': True, 'deleted': ok, 'errors': errs, 'groups': ENGINE.groups_to_json()})

@app.route('/api/remove', methods=['POST'])
def api_remove():
    data = request.get_json(force=True, silent=True) or {}
    paths = data.get('paths', [])
    if not paths: return jsonify({'ok': False, 'msg': '未提供路径'})
    removed = ENGINE.remove_from_groups([Path(p) for p in paths])
    return jsonify({'ok': True, 'removed': removed, 'groups': ENGINE.groups_to_json()})

@app.route('/api/keepone', methods=['POST'])
def api_keepone():
    data = request.get_json(force=True, silent=True) or {}
    paths = data.get('paths', [])
    if not paths: return jsonify({'ok': False, 'msg': '未提供路径'})
    from engine import LOSSLESS_RANK
    plist = [Path(p) for p in paths]
    # 按 hash 分桶，每桶仅留无损优先+体积最大
    hmap = {}
    for p in plist:
        try: h = ENGINE._hash_of(p)
        except Exception: h = str(p)
        hmap.setdefault(h, []).append(p)
    kept, checked = [], []
    for h, bucket in hmap.items():
        if len(bucket) == 1: kept.append(str(bucket[0])); continue
        best = bucket[0]; br = LOSSLESS_RANK.get(best.suffix.lower(), 0); bs = ENGINE.file_infos.get(best, {}).get('size', 0)
        for x in bucket[1:]:
            r = LOSSLESS_RANK.get(x.suffix.lower(), 0); s = ENGINE.file_infos.get(x, {}).get('size', 0)
            if r > br: best, br, bs = x, r, s
            elif r == br and s > bs: best, bs = x, s
        kept.append(str(best))
        for d in bucket:
            if d is not best: checked.append(str(d))
    return jsonify({'ok': True, 'kept': kept, 'checked': checked})

# ---- AI / 刮削配置（读写 engine 的 config.json / scraper_config.json）----
@app.route('/api/ai/config', methods=['GET', 'POST'])
def api_ai_config():
    cfg_file = Path(__file__).parent / 'config.json'
    if request.method == 'POST':
        d = request.get_json(force=True, silent=True) or {}
        cur = json.loads(cfg_file.read_text(encoding='utf-8')) if cfg_file.exists() else {}
        cur.update({k: v for k, v in d.items() if k in ('api_key', 'base_url', 'model', 'max_tokens', 'temperature', 'reasoning_effort')})
        cfg_file.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding='utf-8')
        return jsonify({'ok': True})
    cur = json.loads(cfg_file.read_text(encoding='utf-8')) if cfg_file.exists() else {}
    cur.pop('api_key', None)  # 不回传密钥
    return jsonify({'ok': True, 'config': cur})

@app.route('/api/ai/test', methods=['POST'])
def api_ai_test():
    ok, msg = ENGINE.ai_checker.test_connection()
    return jsonify({'ok': ok, 'msg': msg})

@app.route('/api/scraper/config', methods=['GET', 'POST'])
def api_scraper_config():
    sc = ENGINE.scraper
    if request.method == 'POST':
        d = request.get_json(force=True, silent=True) or {}
        sc.cfg.update({k: v for k, v in d.items() if k in ('enable', 'prefer', 'netease_cookie', 'kugou_signature', 'download_cover')})
        sc.save(); return jsonify({'ok': True})
    cfg = dict(sc.cfg); cfg.pop('netease_cookie', None); cfg.pop('kugou_signature', None)
    return jsonify({'ok': True, 'config': cfg, 'enabled': sc.is_enabled()})

@app.route('/api/scraper/run', methods=['POST'])
def api_scraper_run():
    data = request.get_json(force=True, silent=True) or {}
    paths = data.get('paths', [])
    if not paths: return jsonify({'ok': False, 'msg': '未提供路径'})
    done = 0
    for p in paths:
        info = ENGINE.file_infos.get(Path(p))
        if not info: continue
        info = ENGINE.scraper.scrape(info)
        ENGINE.scraper.write_tags(Path(p), info); done += 1
    return jsonify({'ok': True, 'scraped': done, 'groups': ENGINE.groups_to_json()})

# ---------- SocketIO ----------
@socketio.on('connect')
def on_connect():
    push_log('前端已连接')

# ---------- 启动 ----------
if __name__ == '__main__':
    find_ffmpeg(); find_fpcalc()
    host = os.environ.get('HOST', '0.0.0.0')
    port = int(os.environ.get('PORT', '8000'))
    print(f"[启动] 监听 {host}:{port}  音乐目录={ENGINE.music_dir or '(未配置，请挂载目录后通过 API 指定)'}")
    socketio.run(app, host=host, port=port, allow_unsafe_werkzeug=True)
