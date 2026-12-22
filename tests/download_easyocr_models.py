"""用国内镜像手动下载 easyocr 模型。支持多代理源轮询。"""
import urllib.request, os, sys, time

MODEL_DIR = os.path.expanduser(r"~\.EasyOCR\model")
os.makedirs(MODEL_DIR, exist_ok=True)

# easyocr 1.7.2 需要的 zip 模型（会自动解压）
FILES = {
    "craft_mlt_25k.zip":     "JaidedAI/EasyOCR/releases/download/pre-v1.1.6/craft_mlt_25k.zip",
    "chinese_sim_g2.zip":    "JaidedAI/EasyOCR/releases/download/v1.6.1/chinese_sim_g2.zip",
    "english_g2.zip":       "JaidedAI/EasyOCR/releases/download/v1.6.1/english_g2.zip",
}

# 多个 GitHub 代理前缀
PROXIES = [
    "https://ghproxy.com/https://github.com/",
    "https://ghfast.top/https://github.com/",
    "https://mirror.ghproxy.com/https://github.com/",
    "https://gh-proxy.com/https://github.com/",
    "https://github.com/",  # 原始（可能太慢）
]

def download(url, dst, timeout=300):
    t0 = time.time()
    print(f"  GET {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dst, "wb") as f:
        total = int(r.headers.get("Content-Length", 0))
        got = 0
        while True:
            chunk = r.read(65536)
            if not chunk: break
            f.write(chunk); got += len(chunk)
            pct = got*100//total if total else 0
            mb = got/1024/1024
            print(f"\r    {mb:.1f}MB / {total/1024/1024:.1f}MB ({pct}%) t={time.time()-t0:.0f}s", end="", flush=True)
        print(f"\n  OK {os.path.getsize(dst)/1024/1024:.1f}MB in {time.time()-t0:.0f}s")
        return True

for fname, rel in FILES.items():
    dst = os.path.join(MODEL_DIR, fname)
    if os.path.exists(dst) and os.path.getsize(dst) > 1_000_000:
        print(f"[SKIP] {fname} already {os.path.getsize(dst)/1024/1024:.1f}MB")
        continue
    print(f"\n=== Downloading {fname} ===")
    ok = False
    for prefix in PROXIES:
        url = prefix + rel
        try:
            download(url, dst)
            ok = True
            break
        except Exception as e:
            print(f"  FAIL {prefix} -> {type(e).__name__}: {e}")
            if os.path.exists(dst): os.remove(dst)
    if not ok:
        print(f"!!! FAILED {fname} from all proxies")

print("\nDone. Files in model dir:")
for f in sorted(os.listdir(MODEL_DIR)):
    fp = os.path.join(MODEL_DIR, f)
    print(f"  {f:25s} {os.path.getsize(fp)/1024/1024:6.1f} MB")
