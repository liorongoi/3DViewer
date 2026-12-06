#!/usr/bin/env python3
"""Camera poses with pycolmap, for a server without the colmap program (holo-splat-worker.mjs).

Writes <work>/sparse/<n> and an undistorted dataset in <work>/data (images/ and sparse/), the
same layout `colmap image_undistorter` makes. Exit 2 when the pictures give no reconstruction.

With --group-size, a long video is solved a group of frames at a time, each group starting from
the last frames of the one before, held fixed, and the groups joined into one model (join_groups). With --from-db the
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


def copy_of(rec, work, name):
    """A copy of a reconstruction, through the disk (pycolmap has no copy)."""
    d = os.path.join(work, "groups", name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    rec.write(d)
    return pycolmap.Reconstruction(d), d


def add_frames(acc, rec):
    """Adds the posed frames of `rec` that `acc` does not have yet, without their points."""
    added = 0
    for fid in rec.reg_frame_ids():
        if acc.exists_frame(fid):
            continue
        fr = rec.frame(fid)
        f2 = pycolmap.Frame()
        f2.frame_id = fid
        f2.rig_id = fr.rig_id
        f2.rig_from_world = fr.rig_from_world
        for d in fr.data_ids:
            f2.add_data_id(d)
        acc.add_frame(f2)
        for d in fr.data_ids:
            im = rec.image(d.id)
            # Its keypoints, without the 3D points they belonged to: the points are found again at the end.
            new = pycolmap.Image(name=im.name, points2D=[pycolmap.Point2D(p.xy) for p in im.points2D], camera_id=im.camera_id, image_id=im.image_id)
            new.frame_id = fid
            acc.add_image(new)
        acc.register_frame(fid)
        added += 1
    return added


def join_groups(db, images, work, size, threads, anchor=100):
    """
    Poses of every frame of a long video, a group of frames at a time, so the time grows with
    the length of the video and not much faster as it does for one model. The first group is
    solved on its own. Each next one starts from the last `anchor` frames before it, already
    solved and held fixed: its new frames land in the same coordinates, and the solver only ever
    works on about size + anchor frames. Then the points are found again from the matches of all
    frames with every pose known, which ties the groups into one model.
    """
    names = sorted(os.listdir(images))
    spans = groups_of(len(names), size)
    acc = None
    anchor_dir = ""
    lens_from = 0
    for k, (a, b) in enumerate(spans):
        start = max(0, a - anchor) if anchor_dir else a
        print(f"holo-group {k + 1} {len(spans)} {acc.num_reg_images() if acc else 0} {a - start}", flush=True)
        out = os.path.join(work, "groups", str(k))
        shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out)
        opts = pycolmap.IncrementalPipelineOptions()
        opts.num_threads = threads
        opts.image_names = names[start:b]
        if anchor_dir:
            opts.fix_existing_frames = True
        models = pycolmap.incremental_mapping(db, images, out, options=opts, input_path=anchor_dir)
        if not models:
            print(f"groups: group {k + 1} of {len(spans)} gave no model; left out", file=sys.stderr, flush=True)
            continue
        if anchor_dir:
            # The model that holds the fixed frames: only it is in the same coordinates.
            fixed = set(names[start:a])
            best = max(models.values(), key=lambda r: sum(r.image(i).name in fixed for i in r.reg_image_ids()))
            held = sum(best.image(i).name in fixed for i in best.reg_image_ids())
            if held < 3:
                print(f"groups: group {k + 1} of {len(spans)} did not join the frames before it; left out", file=sys.stderr, flush=True)
                continue
            added = add_frames(acc, best)
        else:
            best = max(models.values(), key=lambda r: r.num_reg_images())
            acc = pycolmap.Reconstruction()
            for cam in best.cameras.values():
                acc.add_camera(cam)
            for rig in best.rigs.values():
                acc.add_rig(rig)
            added = add_frames(acc, best)
        # The lens as the largest group so far solved it (a first group can solve only a few frames).
        if best.num_reg_images() >= lens_from:
            lens_from = best.num_reg_images()
            for cid, cam in best.cameras.items():
                acc.camera(cid).params = cam.params
        # The next group starts from this one's last frames.
        anc, anchor_dir = copy_of(best, work, "anchor")
        keep = set(names[max(a, b - anchor):b])
        for fid in list(anc.reg_frame_ids()):
            if not any(anc.image(d.id).name in keep for d in anc.frame(fid).data_ids):
                anc.deregister_frame(fid)
        anc.write(anchor_dir)
        print(f"groups: group {k + 1} of {len(spans)} (frames {a + 1}-{b}): {added} placed, {acc.num_reg_images()} so far", file=sys.stderr, flush=True)
    if acc is None:
        return None
    print("progress 0.26 joining", flush=True)
    final = os.path.join(work, "sparse", "0")
    shutil.rmtree(os.path.join(work, "sparse"), ignore_errors=True)
    os.makedirs(final)
    opts = pycolmap.IncrementalPipelineOptions()
    opts.num_threads = threads
    print(f"groups: before points: {acc.num_reg_images()} frames, {sum(acc.image(i).num_points2D() for i in acc.reg_image_ids())} keypoints", file=sys.stderr, flush=True)
    rec = pycolmap.triangulate_points(acc, db, images, final, options=opts)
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
