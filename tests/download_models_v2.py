"""下载剩余 easyocr 模型并解压。craft_mlt_25k.zip 已下载。"""
import urllib.request, os, zipfile, shutil

MODEL_DIR = os.path.expanduser(r"~\.EasyOCR\model")
os.makedirs(MODEL_DIR, exist_ok=True)

# 正确的 easyocr 1.7.2 模型 URL (从 config.py)
FILES = {
    "chinese_sim.zip": "JaidedAI/EasyOCR/releases/download/pre-v1.1.6/chinese_sim.zip",
    "english_g2.zip":  "JaidedAI/EasyOCR/releases/download/v1.3/english_g2.zip",
}

PROXIES = [
    "https://gh-proxy.com/https://github.com/",
    "https://ghfast.top/https://github.com/",
]

def download(url, dst):
    print(f"  GET {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=600) as r, open(dst, "wb") as f:
        total = int(r.headers.get("Content-Length", 0))
        got = 0
        while True:
            chunk = r.read(131072)
            if not chunk: break
            f.write(chunk); got += len(chunk)
            pct = got*100//total if total else 0
            print(f"\r    {got/1024/1024:.1f}MB / {total/1024/1024:.1f}MB ({pct}%)", end="", flush=True)
        print(f"\n  OK {os.path.getsize(dst)/1024/1024:.1f}MB")

for fname, rel in FILES.items():
    dst = os.path.join(MODEL_DIR, fname)
    if os.path.exists(dst) and os.path.getsize(dst) > 1_000_000:
        print(f"[SKIP] {fname}")
        continue
    print(f"\n=== {fname} ===")
    for prefix in PROXIES:
        try:
            download(prefix + rel, dst); break
        except Exception as e:
            print(f"  FAIL {prefix} -> {e}")
            if os.path.exists(dst): os.remove(dst)
    else:
        print(f"!!! FAILED {fname}")

# 解压所有 zip → .pth
print("\n=== 解压模型 ===")
for fname in os.listdir(MODEL_DIR):
    fp = os.path.join(MODEL_DIR, fname)
    if fname.endswith(".zip"):
        pth_name = fname.replace(".zip", ".pth")
        pth_path = os.path.join(MODEL_DIR, pth_name)
        if os.path.exists(pth_path) and os.path.getsize(pth_path) > 1_000_000:
            print(f"[SKIP] {pth_name} already exists")
            continue
        print(f"  unzip {fname} → {pth_name}")
        with zipfile.ZipFile(fp, "r") as z:
            # zip 里可能有嵌套目录，找到 .pth 文件
            members = [m for m in z.namelist() if m.endswith(".pth")]
            if not members:
                print(f"  !!! no .pth in {fname}")
                continue
            # 解压第一个 .pth 到目标位置
            with z.open(members[0]) as src, open(pth_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
        print(f"    OK {pth_name} ({os.path.getsize(pth_path)/1024/1024:.1f}MB)")

# 最终列表
print("\n最终模型目录:")
for f in sorted(os.listdir(MODEL_DIR)):
    fp = os.path.join(MODEL_DIR, f)
    print(f"  {f:25s} {os.path.getsize(fp)/1024/1024:6.1f} MB")
