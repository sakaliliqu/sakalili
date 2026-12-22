"""下载 zh_sim_g2 (gen2 中文模型) 并解压。"""
import urllib.request, os, zipfile

MODEL_DIR = os.path.expanduser(r"~\.EasyOCR\model")
os.makedirs(MODEL_DIR, exist_ok=True)

URL = "https://gh-proxy.com/https://github.com/JaidedAI/EasyOCR/releases/download/v1.3/zh_sim_g2.zip"
ZIP = os.path.join(MODEL_DIR, "zh_sim_g2.zip")
PTH = os.path.join(MODEL_DIR, "zh_sim_g2.pth")

if os.path.exists(PTH) and os.path.getsize(PTH) > 10_000_000:
    print(f"[SKIP] {PTH} exists ({os.path.getsize(PTH)/1024/1024:.1f}MB)")
else:
    print(f"Downloading zh_sim_g2.zip ...")
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=600) as r, open(ZIP, "wb") as f:
        total = int(r.headers.get("Content-Length", 0))
        got = 0
        while True:
            chunk = r.read(131072)
            if not chunk: break
            f.write(chunk); got += len(chunk)
            pct = got*100//total if total else 0
            print(f"\r  {got/1024/1024:.1f}/{total/1024/1024:.1f}MB ({pct}%)", end="", flush=True)
        print(f"\n  zip OK ({os.path.getsize(ZIP)/1024/1024:.1f}MB)")

    print("Extracting ...")
    with zipfile.ZipFile(ZIP, "r") as z:
        members = [m for m in z.namelist() if m.endswith(".pth")]
        with z.open(members[0]) as src, open(PTH, "wb") as dst:
            dst.write(src.read())
    print(f"  pth OK ({os.path.getsize(PTH)/1024/1024:.1f}MB)")
    os.remove(ZIP)

print("\nFinal model dir:")
for f in sorted(os.listdir(MODEL_DIR)):
    fp = os.path.join(MODEL_DIR, f)
    print(f"  {f:25s} {os.path.getsize(fp)/1024/1024:6.1f} MB")
