#!/usr/bin/env python3
"""Camera poses with pycolmap, for a server without the colmap program (holo-splat-worker.mjs).

Writes <work>/sparse/<n> and an undistorted dataset in <work>/data (images/ and sparse/), the
same layout `colmap image_undistorter` makes. Exit 2 when the pictures give no reconstruction.

With --group-size, a long video is solved a group of frames at a time, each group added to the
model so far with what is already solved held fixed (join_groups). With --from-db the
features and matches are already in <work>/colmap.db (found by the colmap program on the
graphics card) and only the poses are found here.
"""
import argparse
import os
import shutil
import sys

import pycolmap


def groups_of(n, size):
    """Index ranges [start, end) of about `size` frames each; a short rest joins the last group."""
    if n <= size * 1.5:
        return [(0, n)]
    cuts = list(range(0, n, size))
    if n - cuts[-1] < size // 2:
        cuts.pop()
    return [(a, cuts[i + 1] if i + 1 < len(cuts) else n) for i, a in enumerate(cuts)]


def join_groups(db, images, work, size, threads):
    """
    Poses of every frame of a long video, a group of frames at a time. The first group is solved
    on its own; each next one is added to the model so far, whose poses are then held fixed, so
    the solver only works out the new frames (and is not tempted to bend what is already solved).
    One model from start to end, with the matches between neighbouring groups tying them together.
    """
    names = sorted(os.listdir(images))
    spans = groups_of(len(names), size)
    prev = ""
    rec = None
    for k, (a, b) in enumerate(spans):
        print(f"holo-group {k + 1} {len(spans)} {rec.num_reg_images() if rec else 0}", flush=True)
        out = os.path.join(work, "groups", str(k))
        shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out)
        opts = pycolmap.IncrementalPipelineOptions()
        opts.num_threads = threads
        opts.image_names = names[:b]
        if prev:
            opts.fix_existing_frames = True
        models = pycolmap.incremental_mapping(db, images, out, options=opts, input_path=prev)
        # The model that grew from the one before (or, for the first group, the largest).
        best = max(models.values(), key=lambda r: r.num_reg_images()) if models else None
        if best is None or (rec is not None and best.num_reg_images() <= rec.num_reg_images()):
            print(f"groups: group {k + 1} of {len(spans)} added no frames", file=sys.stderr, flush=True)
            continue
        rec = best
        prev = os.path.join(out, "model")
        os.makedirs(prev, exist_ok=True)
        rec.write(prev)
        print(f"groups: group {k + 1} of {len(spans)} (frames {a + 1}-{b}): {rec.num_reg_images()} frames placed so far", file=sys.stderr, flush=True)
    if rec is None:
        return None
    # One last adjustment of everything together.
    print("progress 0.26 joining", flush=True)
    ba = pycolmap.BundleAdjustmentOptions()
    ba.solver_options.max_num_iterations = 50
    ba.solver_options.num_threads = threads
    pycolmap.bundle_adjustment(rec, ba)
    final = os.path.join(work, "sparse", "0")
    shutil.rmtree(os.path.join(work, "sparse"), ignore_errors=True)
    os.makedirs(final)
    rec.write(final)
    print(f"groups: {rec.num_reg_images()} of {len(names)} frames placed in {len(spans)} groups, {rec.num_points3D()} points", file=sys.stderr, flush=True)
    return final


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--images", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--matcher", choices=["sequential", "exhaustive", "vocabtree"], default="exhaustive")
    ap.add_argument("--vocab-tree", default="")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--from-db", action="store_true", help="features and matches are already in <work>/colmap.db")
    ap.add_argument("--group-size", type=int, default=0, help="solve in groups of this many frames, joined (a long video)")
    a = ap.parse_args()
    # COLMAP's own log lines ("Processed file [i/N]", "Registering image #id (n)") go to stderr,
    # where the worker reads how far each step is.
    try:
        pycolmap.logging.logtostderr = True
        pycolmap.logging.minloglevel = 0
    except AttributeError:
        pass
    db = os.path.join(a.work, "colmap.db")
    sparse = os.path.join(a.work, "sparse")
    os.makedirs(sparse, exist_ok=True)

    if a.from_db:
        return poses_and_data(a, db, sparse)
    reader = pycolmap.ImageReaderOptions()
    reader.camera_model = "OPENCV"
    extraction = pycolmap.FeatureExtractionOptions()
    extraction.num_threads = a.threads
    pycolmap.extract_features(db, a.images, camera_mode=pycolmap.CameraMode.SINGLE if a.matcher == "sequential" else pycolmap.CameraMode.AUTO, reader_options=reader, extraction_options=extraction)
    # Each progress line names the step that starts now (HOLO shows it while it runs).
    print("progress 0.12 matching", flush=True)
    if a.matcher == "sequential":
        pairing = pycolmap.SequentialPairingOptions()
        pairing.overlap = 15
        pycolmap.match_sequential(db, pairing_options=pairing)
    elif a.matcher == "vocabtree" and a.vocab_tree:
        pairing = pycolmap.VocabTreePairingOptions()
        pairing.vocab_tree_path = a.vocab_tree
        pycolmap.match_vocabtree(db, pairing_options=pairing)
    else:
        pycolmap.match_exhaustive(db)
    print("progress 0.2 poses", flush=True)
    return poses_and_data(a, db, sparse)


def poses_and_data(a, db, sparse):
    if a.group_size > 0:
        best = join_groups(db, a.images, a.work, a.group_size, a.threads)
        if best is None:
            print("No camera poses could be found: the pictures do not overlap enough, or are too blurred or too plain.", file=sys.stderr)
            return 2
        data = os.path.join(a.work, "data")
        shutil.rmtree(data, ignore_errors=True)
        pycolmap.undistort_images(data, best, a.images, output_type="COLMAP")
        return 0
    opts = pycolmap.IncrementalPipelineOptions()
    opts.num_threads = a.threads
    models = pycolmap.incremental_mapping(db, a.images, sparse, options=opts)
    print("progress 0.28 poses", flush=True)
    if not models:
        print("No camera poses could be found: the pictures do not overlap enough, or are too blurred or too plain.", file=sys.stderr)
        return 2
    # The largest model is the one to keep. Read them back from disk: the folder numbers pycolmap
    # writes need not match the keys of the models it returns.
    folders = [os.path.join(sparse, d) for d in os.listdir(sparse) if os.path.exists(os.path.join(sparse, d, "images.bin"))]
    best = max(folders, key=lambda d: pycolmap.Reconstruction(d).num_reg_images())
    data = os.path.join(a.work, "data")
    shutil.rmtree(data, ignore_errors=True)
    pycolmap.undistort_images(data, best, a.images, output_type="COLMAP")
    return 0


if __name__ == "__main__":
    sys.exit(main())
