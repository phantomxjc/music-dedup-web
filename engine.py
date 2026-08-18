# -*- coding: utf-8 -*-
"""
音乐去重 + MusicTagger 元数据刮削 引擎  (Web 化版本)
移植自桌面端 v6.6，移除 tkinter/pygame 依赖，新增 HTTP 音频流支持。
"""
import os, sys, re, json, hashlib, logging, threading, subprocess, time
import urllib.request, urllib.parse, urllib.error
from pathlib import Path
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor, as_completed
from mutagen import File as MutagenFile
from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4
from send2trash import send2trash

# ==================== ffmpeg / fpcalc 探测 ====================
HAS_FFMPEG = False
HAS_FPCALC = False

def find_ffmpeg():
    global HAS_FFMPEG
    base = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent
    candidates = [
        base / "ffmpeg", base / "ffmpeg.exe",
        Path("/usr/local/bin/ffmpeg"), Path("/usr/bin/ffmpeg"),
        Path("H:/测试文件夹/ffmpeg.exe"), Path("H:/测试文件夹2/ffmpeg.exe"),
        Path("C:/ffmpeg/bin/ffmpeg.exe"), Path.home() / "ffmpeg" / "bin" / "ffmpeg.exe",
    ]
    for p in candidates:
        if p.exists():
            HAS_FFMPEG = True
            try:
                from pydub import AudioSegment
                AudioSegment.converter = str(p)
            except Exception:
                pass
            return str(p)
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=2)
        HAS_FFMPEG = True
        return "ffmpeg"
    except Exception:
        pass
    return None

def find_fpcalc():
    global HAS_FPCALC
    base = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent
    candidates = [
        base / "fpcalc", base / "fpcalc.exe",
        Path("/usr/local/bin/fpcalc"), Path("/usr/bin/fpcalc"),
        Path("H:/测试文件夹/fpcalc.exe"), Path("H:/测试文件夹2/fpcalc.exe"),
        Path("C:/ffmpeg/bin/fpcalc.exe"), Path.home() / "ffmpeg" / "bin" / "fpcalc.exe",
    ]
    for p in candidates:
        if p.exists():
            try:
                subprocess.run([str(p), "-version"], capture_output=True, check=True, timeout=3)
                HAS_FPCALC = True
                return str(p)
            except Exception:
                continue
    for exe in ("fpcalc", "fpcalc.exe"):
        try:
            r = subprocess.run(["where", exe] if sys.platform == "win32" else ["which", exe],
                                capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                p = Path(r.stdout.strip().split("\n")[0].strip())
                if p.exists():
                    HAS_FPCALC = True
                    return str(p)
        except Exception:
            pass
    HAS_FPCALC = False
    return None

try:
    from pydub import AudioSegment
except Exception:
    AudioSegment = None

logging.getLogger('mutagen').setLevel(logging.ERROR)
logging.getLogger('pydub').setLevel(logging.ERROR)
import warnings
warnings.filterwarnings('ignore', category=RuntimeWarning)

# ==================== 常量 ====================
SUPPORTED = {'.mp3', '.flac', '.wav', '.aac', '.m4a', '.ogg', '.ape', '.wma'}
CACHE_FILE = Path.home() / '.music_dedup_cache.json'
FP_THRESHOLD = 0.85
NAME_SIM = 0.88
SHORT = 4
AI_CONF = 0.98
BATCH = 50
SCAN_THREADS = 4
AI_THREADS = 4

LOSSLESS_RANK = {
    '.flac': 100, '.wav': 95, '.ape': 90, '.m4a': 85,
    '.aac': 40, '.mp3': 10, '.ogg': 10, '.wma': 10,
}
LOSSLESS_FORMATS = {'.flac', '.wav', '.ape', '.m4a'}

# ==================== 工具函数 ====================
def calc_hash(p: Path, algo='sha256'):
    h = hashlib.new(algo)
    with open(p, 'rb') as f:
        while True:
            c = f.read(8192)
            if not c:
                break
            h.update(c)
    return h.hexdigest()

def extract_artist(name: str):
    stem = Path(name).stem
    stem = re.sub(r'^\d+[\.\-_\s]+', '', stem)
    parts = [p.strip() for p in re.split(r'\s*-\s*', stem) if p.strip()]
    if len(parts) >= 2:
        for p in parts:
            if re.fullmatch(r'^[\u4e00-\u9fa5]{2,4}$', p):
                return p
            if re.fullmatch(r'^[A-Za-z][A-Za-z\s\.]{1,14}$', p):
                return p
    return ""

def extract_name(name: str):
    n = Path(name).stem
    for pat in [r'\s*-\s*(副本|复件|copy|duplicate|copie)\s*$',
                r'\s*[(_\[]\s*\d+\s*[)\]]\s*$',
                r'\s*-\s*\d+\s*$',
                r'\s*\(live\)\s*$', r'\s*\(Live\)\s*$']:
        n = re.sub(pat, '', n, flags=re.IGNORECASE)
    n = re.sub(r'^\d+[\.\-_\s]+', '', n)
    n = re.sub(r'[＿]+', '-', n)
    n = re.sub(r'[－—]', '-', n)
    n = re.sub(r'\s*\(DJ版\)\s*$', ' (DJ版)', n, flags=re.IGNORECASE)
    n = re.sub(r'\s*\(Remix\)\s*$', ' (Remix)', n, flags=re.IGNORECASE)
    n = re.sub(r'\s*\(翻唱\)\s*$', ' (翻唱)', n, flags=re.IGNORECASE)
    parts = [p.strip() for p in re.split(r'[－\s_]+', n) if p.strip()]
    if len(parts) <= 1:
        return parts[0] if parts else n
    if len(parts) == 2:
        a, b = parts[0], parts[1]
        def art(s):
            return bool(re.fullmatch(r'^[\u4e00-\u9fa5]{1,4}$', s)) or bool(re.fullmatch(r'^[A-Za-z]{2,15}$', s))
        if art(a) and not art(b): return b
        if art(b) and not art(a): return a
        return a if len(a) >= len(b) else b
    rem = parts[1:]
    if len(rem) == 2:
        a, b = rem[0], rem[1]
        if len(a) <= 4 and len(b) > 4: return b
        if len(b) <= 4 and len(a) > 4: return a
        return a if len(a) >= len(b) else b
    return max(rem, key=len)

def get_info(p: Path):
    info = dict(path=str(p), size=p.stat().st_size, format=p.suffix.lower(),
                duration=0, bitrate=0, title='', artist='', album='',
                raw_song_name='', real_song_name='', filename_artist='',
                ai_confidence=0.0, ai_reason='', ai_verdict='',
                ai_used=False, ai_is_correct=False, scraped=False, _hash=None)
    try:
        a = MutagenFile(p, easy=True)
        if a is not None:
            info['duration'] = int(a.info.length) if hasattr(a.info, 'length') else 0
            info['bitrate'] = getattr(a.info, 'bitrate', 0) or 0
            info['title'] = a.get('title', [''])[0] if a.get('title') else ''
            info['artist'] = a.get('artist', [''])[0] if a.get('artist') else ''
            info['album'] = a.get('album', [''])[0] if a.get('album') else ''
    except Exception:
        pass
    info['raw_song_name'] = info['title'] if info['title'] else extract_name(p.name)
    info['real_song_name'] = info['raw_song_name']
    info['filename_artist'] = info['artist'] or extract_artist(p.name)
    return info

def name_sim(a, b):
    if not a or not b: return 0.0
    a, b = a.strip().lower(), b.strip().lower()
    if a == b: return 1.0
    if len(a) <= SHORT or len(b) <= SHORT: return 0.0
    if a in b:
        ext = b.replace(a, '').strip()
        if re.match(r'^[\s\-_\(\)（）、，。\.\,\s]*(dj|remix|live|翻唱|伴奏|版|cover|inst|instrumental)', ext, re.I):
            return 0.92
        return 0.55
    if b in a:
        ext = a.replace(b, '').strip()
        if re.match(r'^[\s\-_\(\)（）、，。\.\,\s]*(dj|remix|live|翻唱|伴奏|版|cover|inst|instrumental)', ext, re.I):
            return 0.92
        return 0.55
    base = SequenceMatcher(None, a, b).ratio()
    if abs(len(a) - len(b)) == 1 and base > 0.75 and len(a) <= 6:
        base *= 0.65
    return base

def same_group(n1, a1, n2, a2):
    s = name_sim(n1, n2)
    if s >= 0.99: return True
    if s < NAME_SIM: return False
    if a1 and a2 and a1 != a2: return s >= 0.96
    return s >= NAME_SIM

def fmt_time(s):
    return f"{s//60}:{s%60:02d}"

# ==================== 元数据刮削 ====================
class MetadataScraper:
    def __init__(self, cfg_file=None):
        self.cfg_file = Path(cfg_file) if cfg_file else Path(__file__).parent / 'scraper_config.json'
        self.cfg = self._load()

    def _load(self):
        d = dict(enable=False, prefer='auto', netease_cookie='', kugou_signature='', download_cover=True)
        if self.cfg_file.exists():
            try:
                d.update(json.loads(self.cfg_file.read_text(encoding='utf-8')))
            except Exception:
                pass
        return d

    def save(self):
        self.cfg_file.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding='utf-8')

    def is_enabled(self):
        return bool(self.cfg.get('enable', False))

    def _netease_search(self, keyword):
        url = 'https://music.163.com/api/search/get/web?csrf_token=&s=' + urllib.parse.quote(keyword) + '&type=1&limit=5'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://music.163.com/', 'Cookie': self.cfg.get('netease_cookie', '')})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode('utf-8'))
            if data.get('code') != 200: return None
            songs = data.get('result', {}).get('songs', [])
            if not songs: return None
            s = songs[0]
            return dict(title=s.get('name', ''), artist=' / '.join(a.get('name', '') for a in s.get('artists', [])), album=s.get('album', {}).get('name', ''), song_id=s.get('id'), source='netease')
        except Exception as e:
            print(f"[刮削] 网易云搜索异常: {e}", file=sys.stderr); return None

    def _kugou_search(self, keyword):
        url = 'https://complexsearch.kugou.com/v2/search/song?callback=&keyword=' + urllib.parse.quote(keyword) + '&page=1&pagesize=5&platform=WebFilter'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.kugou.com/'})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode('utf-8'))
            songs = data.get('data', {}).get('lists', [])
            if not songs: return None
            s = songs[0]
            return dict(title=s.get('SongName', ''), artist=s.get('SingerName', ''), album=s.get('AlbumName', ''), song_id=s.get('ID'), source='kugou')
        except Exception as e:
            print(f"[刮削] 酷狗搜索异常: {e}", file=sys.stderr); return None

    def search(self, keyword):
        prefer = self.cfg.get('prefer', 'auto')
        order = ['netease', 'kugou'] if prefer != 'kugou' else ['kugou', 'netease']
        for src in order:
            r = getattr(self, '_' + src + '_search')(keyword)
            if r: return r
        return None

    def fetch_cover(self, song_id, source='netease'):
        if source == 'netease' and song_id:
            try:
                req = urllib.request.Request(f'https://music.163.com/api/song/detail/?ids=[{song_id}]', headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://music.163.com/'})
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.loads(r.read().decode('utf-8'))
                songs = data.get('songs', [])
                if songs and songs[0].get('album', {}).get('picUrl'):
                    pic_url = songs[0]['album']['picUrl']
                    if not pic_url.startswith('http'): pic_url = 'https://' + pic_url.lstrip('/')
                    with urllib.request.urlopen(pic_url, timeout=15) as pr:
                        return pr.read()
            except Exception as e:
                print(f"[刮削] 封面获取异常: {e}", file=sys.stderr)
        return None

    def scrape(self, info):
        if not self.is_enabled(): return info
        kw = (info.get('filename_artist', '') + ' ' + (info.get('raw_song_name') or '')).strip()
        if not kw: return info
        res = self.search(kw)
        if not res: return info
        if not info.get('title') and res.get('title'):
            info['title'] = res['title']; info['raw_song_name'] = res['title']
        if not info.get('artist') and res.get('artist'):
            info['artist'] = res['artist']; info['filename_artist'] = res['artist']
        if not info.get('album') and res.get('album'):
            info['album'] = res['album']
        info['scraped'] = True; info['real_song_name'] = info['raw_song_name']
        print(f"[刮削] {Path(info.get('path','')).name}: {res.get('title')} - {res.get('artist')} ({res.get('source')})")
        return info

    def write_tags(self, p: Path, info):
        ext = p.suffix.lower()
        try:
            if ext == '.mp3':
                from mutagen.mp3 import MP3
                audio = MP3(str(p))
                if info.get('title'): audio['TIT2'] = TIT2(encoding=3, text=info['title'])
                if info.get('artist'): audio['TPE1'] = TPE1(encoding=3, text=info['artist'])
                if info.get('album'): audio['TALB'] = TALB(encoding=3, text=info['album'])
                if self.cfg.get('download_cover') and info.get('scraped'):
                    cov = self.fetch_cover(None)
                    if cov: audio['APIC'] = APIC(encoding=3, mime='image/jpeg', type=3, data=cov)
                audio.save()
            elif ext == '.flac':
                audio = FLAC(str(p))
                if info.get('title'): audio['title'] = info['title']
                if info.get('artist'): audio['artist'] = info['artist']
                if info.get('album'): audio['album'] = info['album']
                if self.cfg.get('download_cover') and info.get('scraped'):
                    cov = self.fetch_cover(None)
                    if cov:
                        pic = Picture(); pic.data = cov; pic.type = 3; pic.mime = 'image/jpeg'
                        audio.clear_pictures(); audio.add_picture(pic)
                audio.save()
            elif ext in ('.m4a', '.mp4'):
                audio = MP4(str(p))
                if info.get('title'): audio['\xa9nam'] = info['title']
                if info.get('artist'): audio['\xa9ART'] = info['artist']
                if info.get('album'): audio['\xa9alb'] = info['album']
                audio.save()
            return True
        except Exception as e:
            print(f"[刮削] 写标签失败 {p.name}: {e}", file=sys.stderr); return False

# ==================== AI 校验 ====================
class AISongNameChecker:
    BATCH_PROMPT = """你是专业音乐文件名解析专家。一批音乐文件已用规则引擎提取了歌名，可能有误（如把歌手当歌名）。请逐一判断提取是否正确，有误则给正确歌名。
规则：
1. 只输出纯净歌曲名，不含歌手/编号/专辑/比特率/年份
2. 保留歌名修饰如 "(DJ版)" "(Remix)" "(Live)" "(翻唱)"
3. 提取正确返回 "CORRECT"（全大写）
4. 提取错误返回正确歌名
5. 无法确定返回 "UNKNOWN"（全大写）
输出（严格JSON数组）：
[{"index":0,"original_filename":"原文件名","extracted_name":"提取名","corrected_name":"CORRECT或正确歌名或UNKNOWN","confidence":0.99,"reason":"简短理由"}]
index须与原列表严格对应。待校验列表（序号|原文件名|提取名）：
"""
    GROUP_PROMPT = """判断一组文件是否为同一首歌。
"不过人间"和"路过人间"是完全不同的歌；"演员"和"演员(Live)"是同一首歌；差一个字含义变了的算不同歌。
输出JSON：{"is_same_song":true/false,"confidence":0.99,"reason":"理由","should_split":["应拆分的文件名"]}"""

    def __init__(self, cfg_file=None):
        self.cfg_file = Path(cfg_file) if cfg_file else Path(__file__).parent / 'config.json'
        self.cfg = self._load()

    def _load(self):
        d = dict(api_key="", base_url="https://api.openai.com/v1", model="gpt-3.5-turbo", timeout=120, max_tokens=4000, temperature=0.0, reasoning_effort="low")
        if self.cfg_file.exists():
            try:
                d.update(json.loads(self.cfg_file.read_text(encoding='utf-8')))
            except Exception:
                pass
        return d

    def save(self):
        self.cfg_file.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding='utf-8')

    def configured(self):
        return bool(self.cfg.get('api_key'))

    def _payload(self, m):
        p = dict(model=self.cfg['model'], messages=m, temperature=float(self.cfg.get('temperature', 0.0)), max_tokens=int(self.cfg.get('max_tokens', 4000)))
        if self.cfg.get('reasoning_effort'): p['reasoning_effort'] = self.cfg['reasoning_effort']
        p['response_format'] = {'type': 'json_object'}
        return p

    def _request(self, m):
        req = urllib.request.Request(self.cfg['base_url'].rstrip('/') + '/chat/completions', data=json.dumps(self._payload(m)).encode('utf-8'), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.cfg['api_key']})
        try:
            with urllib.request.urlopen(req, timeout=int(self.cfg.get('timeout', 120))) as r:
                return True, json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode('utf-8', errors='ignore'))
                msg = body.get('error', {})
                if isinstance(msg, dict): msg = msg.get('message', str(body))
                return False, f"HTTP {e.code}: {msg}"
            except Exception:
                return False, f"HTTP {e.code}: {e.reason}"
        except Exception as e:
            return False, str(e)

    def _extract_text(self, d):
        if not isinstance(d, dict): return None
        for k in ('content', 'reasoning', 'text'):
            v = d.get(k)
            if v and v.strip(): return v.strip()
        return None

    def _parse_array(self, t):
        if not t: return None
        try: return json.loads(t)
        except Exception: pass
        m = re.search(r'```(?:json)?\s*(\[.*?\])\s*```', t, re.DOTALL)
        if m:
            try: return json.loads(m.group(1))
            except Exception: pass
        m = re.search(r'\[.*\]', t, re.DOTALL)
        if m:
            try: return json.loads(m.group(0))
            except Exception: pass
        return None

    def _parse_obj(self, t):
        if not t: return None
        try: return json.loads(t)
        except Exception: pass
        m = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', t, re.DOTALL)
        if m:
            try: return json.loads(m.group(1))
            except Exception: pass
        m = re.search(r'\{.*\}', t, re.DOTALL)
        if m:
            try: return json.loads(m.group(0))
            except Exception: pass
        return None

    def test_connection(self):
        if not self.configured(): return False, "API Key 未配置"
        test = "0|0001-38度6-黑龙.wav|38度6\n"
        m = [{"role": "system", "content": self.BATCH_PROMPT + test}, {"role": "user", "content": "请按JSON数组返回。"}]
        ok, res = self._request(m)
        if not ok: return False, f"失败：{res}"
        try:
            txt = self._extract_text(res["choices"][0]["message"])
            if not txt: return False, "空文本"
            p = self._parse_array(txt)
            if not p: return True, "✅ 连通（非标准JSON）"
            return True, f"✅ 成功，收到{len(p)}条"
        except Exception as e:
            return False, str(e)

    def batch_correct(self, file_list_info):
        if not self.configured(): return {}
        lines = [f"{idx}|{fn}|{en}" for idx, (_, fn, en) in enumerate(file_list_info)]
        uc = self.BATCH_PROMPT + "\n".join(lines) + "\n\n请按JSON数组返回。"
        m = [{"role": "system", "content": self.BATCH_PROMPT}, {"role": "user", "content": uc}]
        print(f"🤖 批量发送 {len(file_list_info)} 首给AI...")
        ok, res = self._request(m)
        if not ok: print(f"AI批量失败: {res}", file=sys.stderr); return {}
        try:
            txt = self._extract_text(res["choices"][0]["message"])
            if not txt: return {}
            p = self._parse_array(txt)
            if not p or not isinstance(p, list): print(f"AI无法解析: {txt[:200]}", file=sys.stderr); return {}
            out = {}
            for it in p:
                idx = int(it.get("index", -1))
                if idx < 0 or idx >= len(file_list_info): continue
                corr = str(it.get("corrected_name", "")).strip()
                conf = float(it.get("confidence", 0))
                reason = str(it.get("reason", ""))
                if corr.upper() == "CORRECT": out[idx] = (file_list_info[idx][2], conf, reason, True)
                elif corr.upper() == "UNKNOWN": out[idx] = (file_list_info[idx][2], 0.0, "不确定", False)
                else: out[idx] = (corr, conf, reason, False)
            print(f"✅ AI处理 {len(out)}/{len(file_list_info)} 首")
            return out
        except Exception as e:
            print(f"AI批量异常: {e}", file=sys.stderr); return {}

    def verify_group(self, gi):
        if not self.configured(): return None
        lines = ["判断是否为同一首歌：\n"]
        for i, info in enumerate(gi, 1):
            lines.append(f"{i}. {info.get('filename_artist','')} | {info.get('song_name','')} | {info.get('artist','')}")
        lines.append('\n注意："不过人间"和"路过人间"是不同歌。返回JSON。')
        m = [{"role": "system", "content": self.GROUP_PROMPT}, {"role": "user", "content": "\n".join(lines)}]
        ok, res = self._request(m)
        if not ok: return None
        try:
            txt = self._extract_text(res["choices"][0]["message"])
            p = self._parse_obj(txt)
            if not p: return None
            return (bool(p.get("is_same_song", True)), float(p.get("confidence", 0)), str(p.get("reason", "")), p.get("should_split", []))
        except Exception:
            return None

# ==================== 去重引擎 ====================
class DedupEngine:
    def __init__(self, cache_file=None, music_dir=None):
        self.cache_file = Path(cache_file) if cache_file else CACHE_FILE
        self.music_dir = Path(music_dir) if music_dir else None
        self.cache = self._load()
        self.fp_cache = self.cache.get('fp', {})
        self.hash_cache = self.cache.get('hash', {})
        self.file_infos = {}
        self.file_paths = []
        self.raw_groups = []
        self.final_groups = []
        self.fpcalc_path = None
        self.ai_checker = AISongNameChecker()
        self.scraper = MetadataScraper()
        self.scan_threads = SCAN_THREADS
        self.ai_threads = AI_THREADS
        self.batch_size = BATCH
        self.auto_checked = []

    def _load(self):
        if self.cache_file.exists():
            try: return json.loads(self.cache_file.read_text(encoding='utf-8'))
            except Exception: pass
        return {'fp': {}, 'hash': {}}

    def _save(self):
        self.cache['fp'] = self.fp_cache; self.cache['hash'] = self.hash_cache
        try: self.cache_file.write_text(json.dumps(self.cache, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception: pass

    def _scan_one(self, p, out_dict, idx):
        try:
            info = get_info(p)
            if self.scraper and self.scraper.is_enabled(): info = self.scraper.scrape(info)
            out_dict[idx] = (p, info)
        except Exception as e:
            print(f"[scan] {p.name} 处理异常: {e}", file=sys.stderr); out_dict[idx] = (p, None)

    def scan(self, folder, cb=None):
        try: all_files = list(folder.rglob('*'))
        except Exception as e:
            print(f"[scan] 遍历失败: {e}", file=sys.stderr); return []
        total = len(all_files); results = {}; max_workers = max(1, int(self.scan_threads))
        def _submit_all(ex):
            futs = {}; idx = 0
            for p in all_files:
                if p.is_file() and p.suffix.lower() in SUPPORTED:
                    futs[ex.submit(self._scan_one, p.resolve(), results, idx)] = idx; idx += 1
            return futs, idx
        ex = None
        try:
            ex = ThreadPoolExecutor(max_workers=max_workers); futs, _ = _submit_all(ex); done = 0
            for fut in as_completed(futs):
                done += 1
                try: fut.result()
                except Exception as e: print(f"[scan] future异常: {e}", file=sys.stderr)
                if cb and done % 50 == 0: cb(done / max(total, 1) * 0.25, f"扫描 {done}/{total}")
        except RuntimeError as e:
            if "shutdown" in str(e):
                print("[scan] executor 已关闭，重建线程池重试...", file=sys.stderr)
                try:
                    if ex is not None: ex.shutdown(wait=False, cancel_futures=True)
                except Exception: pass
                ex = ThreadPoolExecutor(max_workers=max_workers); futs, _ = _submit_all(ex); done = 0
                for fut in as_completed(futs):
                    done += 1
                    try: fut.result()
                    except Exception as ex2: print(f"[scan] future异常: {ex2}", file=sys.stderr)
                    if cb and done % 50 == 0: cb(done / max(total, 1) * 0.25, f"扫描 {done}/{total}")
            else: raise
        finally:
            if ex is not None:
                try: ex.shutdown(wait=True)
                except Exception: pass
        for i in sorted(results.keys()):
            p, info = results[i]
            if info is None: continue
            self.file_infos[p] = info; self.file_paths.append(p)
        files = [p for p in self.file_paths if p in self.file_infos]
        if cb: cb(0.25, f"✅ 扫描完成 {len(files)} 个音频文件")
        return files

    def ai_batch_correct(self, files, cb=None):
        total = len(files)
        batch_data = [(idx, p.name, self.file_infos[p]['raw_song_name']) for idx, p in enumerate(files)]
        if cb: cb(0.25, f"🤖 批量AI校验 {total} 首...")
        chunks = [batch_data[i:i+self.batch_size] for i in range(0, len(batch_data), self.batch_size)]
        max_workers = max(1, int(self.ai_threads))
        def _run(ex):
            futs = {}
            for ci, chunk in enumerate(chunks): futs[ex.submit(self.ai_checker.batch_correct, chunk)] = (ci, chunk)
            done = 0
            for fut in as_completed(futs):
                done += 1; ci, chunk = futs[fut]
                try: res = fut.result()
                except Exception as e: print(f"[AI] 批异常: {e}", file=sys.stderr); res = None
                if res:
                    base = ci * self.batch_size
                    for idx, (cn, cf, cr, ic) in res.items():
                        ai = base + idx
                        if ai >= len(files): continue
                        p = files[ai]; info = self.file_infos[p]
                        info['ai_confidence'] = cf; info['ai_reason'] = cr; info['ai_verdict'] = '正确' if ic else '错误'
                        if not ic and cn and cf >= AI_CONF: info['real_song_name'] = cn; info['ai_used'] = True
                        else: info['real_song_name'] = info['raw_song_name']; info['ai_used'] = False
                if cb: cb(0.25 + 0.35 * (done / max(len(chunks), 1)), f"🤖 AI处理 {done}/{len(chunks)} 批")
        ex = None
        try:
            ex = ThreadPoolExecutor(max_workers=max_workers); _run(ex)
        except RuntimeError as e:
            if "shutdown" in str(e):
                try:
                    if ex is not None: ex.shutdown(wait=False, cancel_futures=True)
                except Exception: pass
                ex = ThreadPoolExecutor(max_workers=max_workers); _run(ex)
            else: raise
        finally:
            if ex is not None:
                try: ex.shutdown(wait=True)
                except Exception: pass
        if cb: cb(0.6, "✅ AI批量完成")

    def _hash_of(self, p):
        info = self.file_infos.get(p)
        if info is None: return calc_hash(p)
        if info.get('_hash'): return info['_hash']
        h = calc_hash(p); info['_hash'] = h; return h

    def group_by_name(self, files, cb=None):
        buckets = {}
        for p in files:
            info = self.file_infos.get(p)
            if info is None: continue
            key = info['real_song_name'].strip().lower()
            if not key: continue
            buckets.setdefault(key, []).append(p)
        groups = []; keys = list(buckets.keys()); visited = set(); total = len(keys)
        for i, k1 in enumerate(keys):
            if k1 in visited: continue
            g = list(buckets[k1]); visited.add(k1)
            a1 = self.file_infos.get(g[0], {}).get('filename_artist', '')
            for k2 in keys[i+1:]:
                if k2 in visited: continue
                if k1 == k2: visited.add(k2); continue
                if len(k1) <= SHORT or len(k2) <= SHORT: continue
                if k1 not in k2 and k2 not in k1:
                    if name_sim(k1, k2) < NAME_SIM: continue
                g2 = buckets.get(k2, [])
                if not g2: continue
                a2 = self.file_infos.get(g2[0], {}).get('filename_artist', '')
                if same_group(k1, a1, k2, a2): g.extend(g2); visited.add(k2)
            if len(g) > 1: groups.append(g)
            if cb: cb(0.6 + 0.15 * ((i+1) / max(total, 1)), f"分组 {i+1}/{total}")
        cleaned, _ = self._dedup_within(groups); self.raw_groups = cleaned; return cleaned

    def ai_verify_groups(self, groups, cb=None):
        fg = []; total = len(groups)
        for i, group in enumerate(groups):
            if cb: cb(0.75 + 0.2 * ((i+1) / max(total, 1)), f"AI校验组 {i+1}/{total}")
            gi = [{'filename': p.name, 'song_name': self.file_infos.get(p, {}).get('real_song_name', ''), 'artist': self.file_infos.get(p, {}).get('filename_artist', ''), 'path': p} for p in group]
            r = self.ai_checker.verify_group(gi)
            if not r: fg.append(group); continue
            same, conf, reason, split = r
            print(f"组{i+1}: same={same} conf={conf:.0%} reason={reason}")
            if same and conf >= AI_CONF:
                for p in group: self.file_infos.get(p, {})['ai_group_verdict'] = '同首歌'; fg.append(group)
            elif split:
                ss = set(split); kept = []; removed = []
                for p in group:
                    if p.name in ss: removed.append(p)
                    else: kept.append(p)
                if len(kept) > 1:
                    fg.append(kept)
                    for p in kept: self.file_infos.get(p, {})['ai_group_verdict'] = '同首歌'
                for p in removed:
                    self.file_infos.get(p, {})['ai_group_verdict'] = '不同歌'; self.file_infos.get(p, {})['ai_split_reason'] = reason
                print(f"  拆分: 留{len(kept)} 出{len(removed)}")
            else:
                for p in group:
                    self.file_infos.get(p, {})['ai_group_verdict'] = '不同歌'; self.file_infos.get(p, {})['ai_split_reason'] = reason
                print(f"  解散: {reason}")
        self.final_groups = fg

    def fingerprint(self, p):
        st = p.stat(); key = f"{p}|{st.st_size}|{st.st_mtime}"
        if self.fpcalc_path:
            if key in self.fp_cache: return ('fp', self.fp_cache[key])
            try:
                env = os.environ.copy(); env['PATH'] = str(Path(self.fpcalc_path).parent) + os.pathsep + env.get('PATH', '')
                _, fp = acoustid.fingerprint_file(str(p))
                if fp: self.fp_cache[key] = fp; return ('fp', fp)
            except Exception as e: print(f"[指纹] fpcalc {p.name} 异常: {e}", file=sys.stderr)
        if key in self.hash_cache: return ('hash', self.hash_cache[key])
        h = calc_hash(p); self.hash_cache[key] = h; return ('hash', h)

    def by_audio(self, files, cb=None):
        fps = {}; total = len(files); max_workers = max(1, int(self.scan_threads))
        def _submit(ex): return {ex.submit(self.fingerprint, p): p for p in files}
        ex = None
        try:
            ex = ThreadPoolExecutor(max_workers=max_workers); futs = _submit(ex); done = 0
            for fut in as_completed(futs):
                done += 1; p = futs[fut]
                try: kind, val = fut.result()
                except Exception as e: print(f"[指纹] {p.name} 异常: {e}", file=sys.stderr); kind, val = None, None
                if val: fps[p] = (kind, val)
                if cb: cb(0.6 + 0.35 * (done / max(total, 1)), f"指纹 {done}/{total}")
        except RuntimeError as e:
            if "shutdown" in str(e):
                try:
                    if ex is not None: ex.shutdown(wait=False, cancel_futures=True)
                except Exception: pass
                ex = ThreadPoolExecutor(max_workers=max_workers); futs = _submit(ex); done = 0
                for fut in as_completed(futs):
                    done += 1; p = futs[fut]
                    try: kind, val = fut.result()
                    except Exception as ex2: print(f"[指纹] {p.name} 异常: {ex2}", file=sys.stderr); kind, val = None, None
                    if val: fps[p] = (kind, val)
                    if cb: cb(0.6 + 0.35 * (done / max(total, 1)), f"指纹 {done}/{total}")
            else: raise
        finally:
            if ex is not None:
                try: ex.shutdown(wait=True)
                except Exception: pass
        items = list(fps.items()); ic = len(items); groups = []; visited = set()
        for i, (p1, (kind1, v1)) in enumerate(items):
            if p1 in visited: continue
            g = [p1]
            for j in range(i+1, ic):
                p2, (kind2, v2) = items[j]
                if p2 in visited: continue
                match = False
                if kind1 == 'fp' and kind2 == 'fp':
                    if len(v1) < 200 and len(v2) < 200:
                        if v1 == v2: match = True
                    elif SequenceMatcher(None, v1, v2).ratio() >= FP_THRESHOLD: match = True
                else:
                    if v1 == v2: match = True
                if match: g.append(p2); visited.add(p2)
            if len(g) > 1: groups.append(g); visited.add(p1)
        cleaned, _ = self._dedup_within(groups); self._save(); return cleaned

    def _pick_keeper(self, plist):
        if not plist: return None
        if len(plist) == 1: return plist[0]
        best = plist[0]; best_rank = LOSSLESS_RANK.get(best.suffix.lower(), 0); best_size = self.file_infos.get(best, {}).get('size', 0)
        for p in plist[1:]:
            rank = LOSSLESS_RANK.get(p.suffix.lower(), 0); sz = self.file_infos.get(p, {}).get('size', 0)
            if rank > best_rank: best, best_rank, best_size = p, rank, sz
            elif rank == best_rank and sz > best_size: best, best_size = p, sz
        return best

    def _dedup_within(self, groups):
        cleaned = []; auto_checked = []
        for g in groups:
            hmap = {}
            for p in g:
                try: h = self._hash_of(p)
                except Exception: h = str(p)
                hmap.setdefault(h, []).append(p)
            kept = []
            for h, plist in hmap.items():
                if len(plist) == 1: kept.append(plist[0])
                else:
                    keeper = self._pick_keeper(plist); kept.append(keeper)
                    for dup in plist:
                        if dup is not keeper: auto_checked.append(dup)
            if len(kept) > 1: cleaned.append(kept)
        return cleaned, auto_checked

    def dedup_within_groups(self, groups):
        cleaned, _ = self._dedup_within(groups); return cleaned

    def auto_keep_one_all_groups(self, groups):
        new_groups = []; auto_checked = []
        for g in groups:
            if len(g) < 2: continue
            cleaned, checked = self._dedup_within([g])
            if cleaned: new_groups.extend(cleaned); auto_checked.extend(checked)
        return new_groups, auto_checked

    def remove_from_groups(self, paths_to_remove):
        remove_set = {str(p) for p in paths_to_remove}; new_groups = []; removed = 0
        for g in self.final_groups:
            ng = [p for p in g if str(p) not in remove_set]
            if len(ng) > 1: new_groups.append(ng)
            else: removed += 1
        self.final_groups = new_groups; return removed

    def _merge_groups(self, g1, g2):
        if not g1: return list(g2)
        if not g2: return list(g1)
        path_to_group = {}; groups = []
        for g in g1:
            s = set(g); groups.append(s)
            for p in g: path_to_group[p] = groups[-1]
        for g in g2:
            linked = set()
            for p in g:
                if p in path_to_group: linked.add(path_to_group[p])
            if not linked:
                s = set(g); groups.append(s)
                for p in g: path_to_group[p] = groups[-1]
            else:
                base = linked.pop(); base.update(g)
                for p in g: path_to_group[p] = base
                for other in linked:
                    base.update(other); groups = [x for x in groups if x is not other]
        return [list(s) for s in groups if len(s) > 1]

    def run(self, folder, mode, use_ai=False, cb=None):
        try:
            self.fpcalc_path = find_fpcalc()
            fp_note = "✅ fpcalc已找到" if self.fpcalc_path else "⚠️ fpcalc未找到，指纹退化为哈希"
            cb and cb(0, fp_note)
            files = self.scan(folder, cb)
            if not files: cb and cb(1.0, "❌ 未找到音频文件"); return
            if use_ai and self.ai_checker.configured(): self.ai_batch_correct(files, cb)
            else:
                for p in files:
                    info = self.file_infos.get(p)
                    if info: info['real_song_name'] = info['raw_song_name']
            name_groups = []; audio_groups = []
            if mode in ('filename', 'both'): name_groups = self.group_by_name(files, cb)
            if mode in ('audio', 'both'): audio_groups = self.by_audio(files, cb)
            if mode == 'both': self.final_groups = self._merge_groups(name_groups, audio_groups)
            elif mode == 'filename': self.final_groups = name_groups
            else: self.final_groups = audio_groups
            if use_ai and self.ai_checker.configured() and mode in ('filename', 'both'): self.ai_verify_groups(self.final_groups, cb)
            new_groups, auto_checked = self.auto_keep_one_all_groups(self.final_groups)
            self.final_groups = new_groups; self.auto_checked = [str(p) for p in auto_checked]
            note = f"✅ 完成! 共{len(self.final_groups)}组"
            if auto_checked: note += f"（自动勾选{len(auto_checked)}个多余副本待删，无损格式优先）"
            cb and cb(1.0, note)
        except Exception as e:
            import traceback; tb = traceback.format_exc(); print(f"[run] 扫描线程异常: {e}\n{tb}", file=sys.stderr)
            try: cb and cb(1.0, f"❌ 扫描失败: {e}")
            except Exception: pass

    # ---------- Web 辅助：序列化分组/文件信息 ----------
    def groups_to_json(self):
        out = []
        for i, g in enumerate(self.final_groups):
            items = []
            for p in g:
                info = self.file_infos.get(p, {})
                items.append(dict(
                    path=str(p), name=p.name, format=info.get('format', p.suffix.lower()).lstrip('.'),
                    title=info.get('title', ''), raw=info.get('raw_song_name', ''),
                    final=info.get('real_song_name', ''), artist=info.get('filename_artist', ''),
                    album=info.get('album', ''), size=info.get('size', 0),
                    duration=info.get('duration', 0), bitrate=info.get('bitrate', 0),
                    ai_verdict=info.get('ai_verdict', ''), ai_group=info.get('ai_group_verdict', ''),
                    ai_conf=info.get('ai_confidence', 0), ai_reason=info.get('ai_reason', ''),
                    scraped=bool(info.get('scraped', False)), hash=info.get('_hash') or ''))
            out.append(dict(id=i, song=items[0].get('final') or items[0].get('raw') or f'组{i+1}',
                            artist=items[0].get('artist', ''), count=len(items), items=items))
        return out

    def file_info_to_json(self, p):
        info = self.file_infos.get(p, {})
        return dict(path=str(p), name=p.name, format=info.get('format', p.suffix.lower()).lstrip('.'),
                    title=info.get('title', ''), raw=info.get('raw_song_name', ''),
                    final=info.get('real_song_name', ''), artist=info.get('filename_artist', ''),
                    album=info.get('album', ''), size=info.get('size', 0),
                    duration=info.get('duration', 0), bitrate=info.get('bitrate', 0),
                    ai_verdict=info.get('ai_verdict', ''), ai_group=info.get('ai_group_verdict', ''),
                    ai_conf=info.get('ai_confidence', 0), ai_reason=info.get('ai_reason', ''),
                    scraped=bool(info.get('scraped', False)))

    def get_audio_bytes(self, p, start=0, end=None):
        """返回 (mime, bytes)。优先原文件；无损/非常规格式经 pydub 转 WAV 片段。"""
        ext = p.suffix.lower()
        if ext in ('.mp3', '.wav', '.ogg'):
            with open(p, 'rb') as f:
                f.seek(start)
                data = f.read(end - start) if end else f.read()
            return ('audio/mpeg' if ext == '.mp3' else ('audio/ogg' if ext == '.ogg' else 'audio/wav')), data
        if AudioSegment is not None and HAS_FFMPEG:
            try:
                seg = AudioSegment.from_file(str(p))
                chunk = seg[start:end] if end else seg[start:]
                import io; buf = io.BytesIO(); chunk.export(buf, format='wav'); return 'audio/wav', buf.getvalue()
            except Exception as e: print(f"[audio] 转码失败 {p.name}: {e}", file=sys.stderr)
        with open(p, 'rb') as f:
            f.seek(start); data = f.read(end - start) if end else f.read()
        return 'application/octet-stream', data
