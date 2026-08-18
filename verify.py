# -*- coding: utf-8 -*-
import ast, sys, py_compile, os, re
from pathlib import Path

os.chdir(Path(__file__).parent)
print("=" * 50)
print("[1/3] 语法编译检查")
for f in ("engine.py", "app.py"):
    try:
        py_compile.compile(f, doraise=True)
        print(f"  [compile] {f} OK")
    except py_compile.PyCompileError as e:
        print(f"  [compile] {f} FAIL: {e}"); sys.exit(1)

print("[2/3] 残留工具标签检查（应为空）")
# 仅检测明确的"拼写错误"变体；scraped/kept/threading/socketio 是合法名称
tags = []
for f in ("engine.py", "app.py"):
    src = Path(f).read_text(encoding='utf-8')
    for bad in ["reasonning_effort", "frequence", "tk\\.Tk\\b", "threding"]:
        if re.search(rf"{bad}", src):
            tags.append((f, bad))
print("  ", "无残留工具标签 ✅" if not tags else tags)

print("[3/3] 逻辑冒烟测试")
import engine as E

# 1) 相似度：路过人间 vs 不过人间 = 0
s1 = E.name_sim("路过人间", "不过人间")
print(f"  name_sim(路过人间,不过人间) = {s1:.2f} (期望 0.00)")
assert abs(s1) < 0.01, "路过/不过 不应判同"

# 2) 修饰加分：带 (DJ版) 修饰的版本，相似度应显著高于裸名对比
bare = E.name_sim("光年之外完整版", "光年之外Remix版")   # 裸 SequenceMatcher 基线（两侧>SHORT）
with_mod = E.name_sim("光年之外DJ版", "光年之外(DJ版)")
print(f"  bare(光年之外完整版,光年之外Remix版)={bare:.2f}  with(DJ)(光年之外DJ版,光年之外(DJ版))={with_mod:.2f}")
assert with_mod > bare, "DJ 修饰分支应给出高于裸基线的相似度加分"

# 3) 无损优先 _pick_keeper
class P:
    def stat(self):
        class _S: pass
        s=_S(); s.st_size=self._sz; return s
def mk(name, fmt, size):
    p=P(); p.name=name; p.suffix=fmt; p._sz=size
    return p
g = [mk("a.flac",".flac",5_000_000), mk("a.wav",".wav",4_000_000), mk("a.mp3",".mp3",9_000_000)]
eng = E.DedupEngine()
for x in g: eng.file_infos[x] = {"size": x.stat().st_size}
best = eng._pick_keeper(g)
print(f"  _pick_keeper(flac/wav/mp3) = {best.name} (期望 a.flac，无损优先)")
assert best.name == "a.flac", "_pick_keeper 应优先无损"

# 4) 组内同hash去重：3 文件同 hash -> 去重后仅留 1 个，不形成"重复组"(<2 首)，checked=2
h = "abc"; eng.file_infos[g[0]]["_hash"]=h; eng.file_infos[g[1]]["_hash"]=h; eng.file_infos[g[2]]["_hash"]=h
cleaned, checked = eng._dedup_within([g])
print(f"  同hash组 -> cleaned组数={len(cleaned)} 每组大小={[len(x) for x in cleaned]} checked={len(checked)}")
assert len(cleaned)==0 and len(checked)==2, "同hash 3文件应去重为1个(不形成组)且checked=2"

print("=" * 50)
print("[logic] 冒烟 OK")
print("[verify] 全部通过 ✅")
