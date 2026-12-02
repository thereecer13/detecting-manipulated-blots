"""Find the same picture (or an overlapping field) shown for different Proteintech products.

Every image is compared against every other one, at any scale/rotation/mirror:

1. Byte-identical files listed under more than one image URL (the crawler names files by content hash).
2. SIFT keypoints (watermark corner masked) of all images go into one nearest-neighbour index; near-identical
   descriptors in another image vote for that image pair.
3. Pairs with >= MIN_VOTES votes are matched directly (ratio test) and fitted with a similarity transform
   (also against the mirrored image); a pair is kept with >= MIN_INL inliers spread over >= MIN_SPAN of the
   smaller image side.

Each kept pair is tagged: "same_product" (same catalog number), "same_antibody" (same clone/lot stem, e.g.
60123-2-Ig vs 60123-2-PBS, which legitimately share validation pictures) or "different" (the interesting case).

    python3 cross_reuse.py index.jsonl images_dir --out pairs.json [--jobs 3]
"""
import argparse, json, re
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import cv2, numpy as np
from PIL import Image

SIDE, NKP = 800, 700
NN_K, NN_D2 = 6, 0.08          # RootSIFT squared distance
MIN_VOTES, RATIO, MIN_INL, MIN_SPAN = 12, 0.8, 12, 0.15


def load(path):
    g = np.asarray(Image.open(path).convert("L")); h, w = g.shape; s = SIDE / max(h, w)
    return cv2.resize(g, (round(w * s), round(h * s)), interpolation=cv2.INTER_AREA) if s < 1 else g


def feats(g):
    h, w = g.shape; m = np.full((h, w), 255, np.uint8); m[int(0.86 * h):, int(0.45 * w):] = 0
    kp, d = cv2.SIFT_create(nfeatures=NKP).detectAndCompute(g, m)
    if d is None or len(kp) < 8: return np.zeros((0, 2), np.float32), np.zeros((0, 128), np.float32)
    d = np.sqrt(d / (d.sum(1, keepdims=True) + 1e-7))
    return np.float32([k.pt for k in kp]), d.astype(np.float32)


def _feats(path):
    try: return feats(load(path))
    except Exception: return np.zeros((0, 2), np.float32), np.zeros((0, 128), np.float32)


def stem(cat):
    m = re.match(r"(\d+-\d+)", cat); return m.group(1) if m else cat


def fit(pa, da, pb, db):
    if len(da) < MIN_INL or len(db) < MIN_INL: return 0, 0.0, None
    mm = cv2.BFMatcher(cv2.NORM_L2).knnMatch(da, db, k=2)
    good = [a for a, b in (x for x in mm if len(x) == 2) if a.distance < RATIO * b.distance]
    if len(good) < MIN_INL: return 0, 0.0, None
    src = pa[[m.queryIdx for m in good]]; dst = pb[[m.trainIdx for m in good]]
    M, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0)
    if M is None: return 0, 0.0, None
    k = inl.ravel() > 0
    # one-to-one inliers only (repeated texture can map many points onto one)
    n = min(len({tuple(p) for p in np.round(src[k]).astype(int)}), len({tuple(p) for p in np.round(dst[k]).astype(int)}))
    span = float(np.ptp(src[k], axis=0).max()) if n else 0.0
    return n, span, M


def verify(args):
    fa, fb, images = args
    ga, gb = load(images / fa), load(images / fb)
    pa, da = feats(ga); best = None
    for mirror in (False, True):
        pb, db = feats(gb[:, ::-1].copy() if mirror else gb)
        n, span, M = fit(pa, da, pb, db)
        if n >= MIN_INL and span >= MIN_SPAN * min(ga.shape) and (best is None or n > best["inliers"]):
            sc = float(np.hypot(M[0, 0], M[1, 0]))
            best = {"a": fa, "b": fb, "inliers": n, "span": round(span), "mirrored": mirror, "scale": round(sc, 3),
                    "angle": round(float(np.degrees(np.arctan2(M[1, 0], M[0, 0]))), 1), "M": np.round(M, 4).tolist()}
    return best


if __name__ == "__main__":
    import faiss
    ap = argparse.ArgumentParser(); ap.add_argument("index"); ap.add_argument("images")
    ap.add_argument("--out", required=True); ap.add_argument("--jobs", type=int, default=3)
    a = ap.parse_args(); images = Path(a.images)
    rows = defaultdict(list)
    for l in open(a.index):
        r = json.loads(l)
        if (images / r["file"]).exists() and r["image_url"] not in [q["image_url"] for q in rows[r["file"]]]: rows[r["file"]].append(r)
    files = sorted(rows)
    out = {"n_images": len(files), "identical_files": [], "pairs": []}
    for f in files:
        if len({r["catalog"] for r in rows[f]}) > 1 or len(rows[f]) > 1:
            cats = sorted({r["catalog"] for r in rows[f]})
            out["identical_files"].append({"file": f, "urls": [r["image_url"] for r in rows[f]], "catalogs": cats,
                                           "relation": "same_product" if len(cats) == 1 else "same_antibody" if len({stem(c) for c in cats}) == 1 else "different"})
    with ProcessPoolExecutor(a.jobs) as ex: F = list(ex.map(_feats, [images / f for f in files], chunksize=16))
    D = np.concatenate([d for _, d in F]); owner = np.concatenate([np.full(len(d), i, np.int32) for i, (_, d) in enumerate(F)])
    print(len(files), "images,", len(D), "descriptors", flush=True)
    if len(D) > 100_000:      # exhaustive search is quadratic; an inverted index is ~100x faster and loses few near-identical hits
        nl = int(min(16384, max(256, 4 * np.sqrt(len(D)))))
        ix = faiss.index_factory(128, f"IVF{nl},Flat"); ix.train(D[np.random.default_rng(0).choice(len(D), min(len(D), 60 * nl), replace=False)]); ix.nprobe = 8
    else: ix = faiss.IndexFlatL2(128)
    ix.add(D); votes = defaultdict(int)
    for s in range(0, len(D), 20000):
        d2, nn = ix.search(D[s:s + 20000], NN_K)
        if s % 200000 == 0: print("searched", s, flush=True)
        for q in range(len(nn)):
            seen = set()
            for dist, j in zip(d2[q], nn[q]):
                if j < 0 or dist > NN_D2: continue
                o = owner[j]
                if o != owner[s + q] and o not in seen: seen.add(o); votes[(min(o, owner[s + q]), max(o, owner[s + q]))] += 1
    cand = [(files[i], files[j], images) for (i, j), v in votes.items() if v >= MIN_VOTES]
    print(len(cand), "candidate pairs; top votes", sorted(votes.values())[-10:], flush=True)
    with ProcessPoolExecutor(a.jobs) as ex:
        for r in ex.map(verify, cand, chunksize=4):
            if not r: continue
            ca, cb = rows[r["a"]][0], rows[r["b"]][0]
            r.update(url_a=ca["image_url"], url_b=cb["image_url"], catalog_a=ca["catalog"], catalog_b=cb["catalog"],
                     relation="same_product" if ca["catalog"] == cb["catalog"] else "same_antibody" if stem(ca["catalog"]) == stem(cb["catalog"]) else "different")
            out["pairs"].append(r)
    out["pairs"].sort(key=lambda r: -r["inliers"])
    json.dump(out, open(a.out, "w"), indent=1)
    from collections import Counter
    print("identical files:", Counter(r["relation"] for r in out["identical_files"]), "| overlapping pairs:", Counter(r["relation"] for r in out["pairs"]))
