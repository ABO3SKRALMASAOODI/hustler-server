"""Pure dependency planning shared by ordinary and canvas rendering.

Document versions are not media dependencies. These helpers describe the
source window and the picture that an artifact actually needs.
"""
import copy
import json


def canvas_batches(edl, batch_size=4):
    """Bound source decoders while retaining both sides of every transition.

    Each batch owns whole clips and includes one context clip on either side.
    Only its owned interval is emitted. Global overlays, scoring and mastering
    belong to the final composition, after the base program is joined.
    """
    from timeline import transition_junctions
    inserts = edl.get("inserts") or []
    offsets = [0.0]
    for item in inserts:
        offsets.append(round(offsets[-1] + float(item["duration_s"]), 6))
    transition = (edl.get("effects") or {}).get("transition")
    junctions = transition_junctions(edl, {}, len(inserts)) if transition else set()
    for first in range(0, len(inserts), batch_size):
        last = min(len(inserts), first + batch_size)
        left, right = max(0, first - 1), min(len(inserts), last + 1)
        items = copy.deepcopy(inserts[left:right])
        for item in items:
            item["at_output_s"] = 0.0
        chunk = {"keep": [], "canvas": copy.deepcopy(edl["canvas"]),
                 "inserts": items}
        if transition:
            chunk["effects"] = {"transition": {
                **transition, "junctions": sorted(
                    j - left for j in junctions if left <= j < right - 1)}}
        yield {"edl": chunk, "start": offsets[first], "end": offsets[last],
               "trim_start": offsets[first] - offsets[left],
               "input_first": left, "input_last": right, "owned_last": last}


def canonical_program(edl):
    """Remove organizational cuts before compiling media dependencies.

    Only explicitly marked subdivisions are joined. Historical authored
    cuts and their transitions retain their existing meaning. A source gap,
    an intervening insert or a changed clip property prevents joining.
    """
    result = copy.deepcopy(edl)
    # Schema validation rounds source spans to centiseconds. Receipts may
    # retain the millisecond playhead (e.g. 8.318 -> 8.32); compare on the
    # same clock so that persistence cannot turn a split into a real cut.
    boundaries = {round(float(t), 2) for t in
                  (result.pop("split_keep_boundaries", None) or [])}
    keep, pre = [], 0.0
    # Imported here to keep source-window planning independent of schemas.
    try:
        from schemas import speed_pieces
    except ImportError:
        from worker_schemas import speed_pieces
    insert_at = [float(i["at_output_s"]) for i in result.get("inserts") or []]
    for start, end in result.get("keep") or []:
        occupied = any(abs(at - pre) < 1e-6 for at in insert_at)
        if (keep and round(float(start), 2) in boundaries and not occupied
                and abs(keep[-1][1] - start) < 1e-6):
            keep[-1][1] = end
        else:
            keep.append([start, end])
        pre += sum((b - a) / rate for a, b, rate in
                   speed_pieces(start, end, result.get("speed") or []))
    result["keep"] = keep
    inserts = []
    canvas = not keep and bool(result.get("canvas"))
    previous_piece_end = None
    for item in result.get("inserts") or []:
        previous = inserts[-1] if inserts else None
        ignore = {"id", "duration_s", "source_start_s"}
        if canvas:
            ignore.add("at_output_s")
        if (previous and item.get("split_parent")
                and previous.get("split_parent") == item["split_parent"]
                and all(previous.get(k) == item.get(k)
                        for k in (set(previous) | set(item)) - ignore)
                and round(float(item.get("source_start_s") or 0), 2)
                    == previous_piece_end):
            previous["duration_s"] = round(previous["duration_s"]
                                           + item["duration_s"], 3)
        else:
            inserts.append(item)
        # Compare each persisted adjacent piece, not a growing merged span:
        # repeated fractional-rate splits can round their source edges by a
        # centisecond without creating a real authored gap.
        previous_piece_end = round(float(item.get("source_start_s") or 0)
                                   + item["duration_s"]
                                   * (item.get("rate") or 1), 2)
    cursor = 0.0
    for item in inserts:
        item.pop("split_parent", None)
        if canvas:
            item["at_output_s"] = round(cursor, 3)
            cursor += item["duration_s"]
    if "inserts" in result:
        result["inserts"] = inserts
    return result


def join_contiguous_keeps(edl):
    """The render's program with every seamless join made one block.

    A join where the next kept span starts exactly where the previous one
    ended, with nothing placed between them, is one continuous take: the
    renderer already plays it without a cut (no crossfade, continuous sound,
    renderer.join_fades) and the block clock is cumulative, so one block ends
    on the same frame as the pieces did. Each piece still cost a branch of a
    split/asplit over the WHOLE source: p6777 (12 Dec 2026, #2494/#419) was a
    74-minute podcast kept whole as 525 contiguous pieces, and its draft
    preview ran split=525 at 0.49x realtime for 1 h 51 min while every agent
    turn waited on it.

    Kept apart: a join with a source gap, an insert at its program time, a
    join between pieces aimed by different focus spans (the renderer reads a
    segment's crop from the span under its midpoint, so a joined run stays
    inside one span), and every join of a program whose transition or
    junction devices name cuts by index or time. Follow, card and span
    edges re-split blocks inside a joined segment as they do inside any
    long take. The EDL saved for the customer is never changed."""
    keep = edl.get("keep") or []
    if len(keep) < 2:
        return edl
    if (edl.get("effects") or {}).get("transition"):
        return edl
    if any(isinstance(it, dict) and it.get("stage") == "junction"
           for it in edl.get("fx") or []):
        return edl
    try:
        from schemas import speed_pieces
    except ImportError:
        from worker_schemas import speed_pieces
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    focus = []
    for span in frame.get("focus_track") or []:
        try:
            focus.append((float(span["t0"]), float(span["t1"])))
        except (KeyError, TypeError, ValueError):
            continue

    def aim(a, b):
        # the focus span the renderer reads for a segment: the one under
        # its midpoint (schemas.FocusSpan), on the source clock
        m = (a + b) / 2.0
        return next((k for k, (t0, t1) in enumerate(focus) if t0 <= m < t1),
                    None)
    # at_output_s is on the pre-insert clock (the keep list alone), and the
    # validator places an insert on a boundary within 0.02 s.
    insert_at = [float(i.get("at_output_s") or 0.0)
                 for i in edl.get("inserts") or []]
    speed = edl.get("speed") or []
    joined, pre = [], 0.0
    for start, end in keep:
        start, end = float(start), float(end)
        seamless = (joined and abs(joined[-1][1] - start) < 1e-6
                    and not any(abs(at - pre) < 0.021 for at in insert_at)
                    and (not focus or aim(*joined[-1]) == aim(start, end)
                         == aim(joined[-1][0], end)))
        if seamless:
            joined[-1][1] = end
        else:
            joined.append([start, end])
        pre += sum((b - a) / rate for a, b, rate in
                   speed_pieces(start, end, speed))
    if len(joined) == len(keep):
        return edl
    result = dict(edl)
    result["keep"] = joined
    return result


def insert_input(item, path, fps, *, copy_timestamps=False):
    """Input options and graph item for a bounded, accurate source read.

    Keep one second of preroll for decoder/filter state. With -copyts (used
    by long main-source selections) FFmpeg retains the original clock;
    otherwise the graph must trim on the rebased input clock. Never mutate
    the saved document or its source-time evidence.
    """
    graph_item = dict(item)
    duration = float(item["duration_s"])
    if item["kind"] == "image":
        return (["-loop", "1", "-t", f"{duration:.3f}",
                 "-r", f"{fps:.3f}", "-i", path], graph_item)
    start = max(0.0, float(item.get("source_start_s") or 0))
    rate = float(item.get("rate") or 1)
    seek = max(0.0, start - 1.0)
    # A little tail allows frame-rate normalization to consume its next
    # frame. trim/atrim still enforce the exact authored interval.
    read_duration = start - seek + duration * rate + 1.0
    options = ["-ss", f"{seek:.3f}"] if seek else []
    if seek and not copy_timestamps:
        graph_item["source_start_s"] = round(start - seek, 3)
    return (options + ["-t", f"{read_duration:.3f}", "-i", path],
            graph_item)


def picture_signature(edl):
    """Conservative identity of the picture, excluding only audio controls.

    Keep durations, caption dependencies and unknown future fields in the
    key. Audio tail length is checked separately by the artifact planner.
    """
    visual = canonical_program(edl)
    # export (16 Nov 2026): the exported FILE's size/bitrate target. Previews
    # never read it, and a final across two targets is never reused or
    # stitched (renderer._run_render_job compares export for finals), so it
    # is not part of the picture.
    for key in ("music", "sfx", "volume", "voiceover", "master", "stem_mix",
                "noise_clean", "export"):
        visual.pop(key, None)
    for item in visual.get("inserts") or []:
        item.pop("mute", None)
    return json.dumps(visual, sort_keys=True, separators=(",", ":"))


def can_reuse_picture(previous, current):
    return picture_signature(previous) == picture_signature(current)


def bounded_windows(duration, fps, reads, blocked, max_reads):
    """Output windows [(a, b)] that each open at most ``max_reads`` video
    reads, or None when the program needs no split or cannot be split.

    A main-source program with dozens of video inserts opened every decoder
    in one ffmpeg: each 4K read holds ~230 MB of frames from launch, so a
    74-clip film needed ~17 GB and the kernel killed the final on the 12 GiB
    batch lane twice (job 144027, p6604, 7 Dec 2026). Rendering the picture
    window by window bounds the decoders by what one window shows.

    reads: [(a, b)] output spans of the video reads (inserts, video
    overlays). blocked: [(a, b)] spans no cut may fall strictly inside
    (graphics, fx, transitions, fades). Cuts land on reads' edges, snapped to
    the frame grid, so no clip is split and every piece is whole frames.
    """
    fps = float(fps)
    eps = 0.5 / fps

    def snap(t):
        return round(round(float(t) * fps) / fps, 6)

    def inside(t, spans):
        return any(a + eps < t < b - eps for a, b in spans)

    end = snap(duration)
    cands = sorted({snap(t) for a, b in reads for t in (a, b)
                    if eps < snap(t) < end - eps})
    cands = [t for t in cands if not inside(t, blocked)
             and not inside(t, reads)] + [end]

    def count(a, b):
        return sum(1 for ra, rb in reads if ra < b - eps and rb > a + eps)

    windows, start = [], 0.0
    while start < end - eps:
        ahead = [t for t in cands if t > start + eps]
        fit = [t for t in ahead if count(start, t) <= max_reads]
        cut = fit[-1] if fit else ahead[0]
        windows.append((start, cut))
        start = cut
    return windows if len(windows) > 1 else None


def parallel_windows(duration, fps, sections, blocked, seamless):
    """Near-equal output windows [(a, b)] to render at the same time, or None.

    One ffmpeg runs its picture chain on one filtergraph thread, so a long 4K
    final left cores idle (#787). blocked: [(a, b)] spans no cut may fall
    strictly inside. seamless(frame) -> True when cutting the programme at
    that output frame gives both sides exactly the frames the whole render
    shows. Each cut takes the nearest such frame within a quarter section."""
    fps = float(fps)
    eps = 0.5 / fps
    total = int(round(float(duration) * fps))
    sections = int(sections)
    if sections < 2 or total < sections * 2:
        return None
    reach = max(1, total // (sections * 4))

    def fits(frame):
        t = frame / fps
        return (not any(a + eps < t < b - eps for a, b in blocked)
                and seamless(frame))

    cuts = []
    for n in range(1, sections):
        target = round(total * n / sections)
        cut = next((f for d in range(reach + 1)
                    for f in ((target - d, target + d) if d else (target,))
                    if fits(f)), None)
        if cut is not None:
            cuts.append(cut)
    if not cuts:
        return None
    edges = [0.0] + [round(f / fps, 6) for f in cuts] + [
        round(total / fps, 6)]
    return list(zip(edges, edges[1:]))


def fold_subframe_clips(inserts, fps):
    """A canvas window's clips with every piece at least one frame long.

    bounded_windows cuts on clip edges snapped to the frame grid, and clip
    edges are rarely on the grid, so a window can open or close on a sliver
    of the neighbouring clip (0.007 s of a 4K phone clip in p6604's window 7,
    job 144133, 8 Dec 2026). A sliver under one frame decodes to no picture:
    its source pass had nothing to encode (ffv1 "Could not open encoder
    before EOF", exit 234) and the final failed three times. It also counted
    as a ninth clip, sending the window down the slow clip-by-clip path.

    The sliver's time goes to its neighbour in the same window: the first
    clip's to the next clip's head, any other to the previous clip's tail.
    The window keeps its length; at most one frame shows the neighbour."""
    frame = 1.0 / float(fps)
    out = [copy.deepcopy(x) for x in inserts or []]
    i = 0
    while len(out) > 1 and i < len(out):
        d = float(out[i].get("duration_s") or 0.0)
        if d >= frame - 1e-6:
            i += 1
            continue
        out.pop(i)
        if i == 0:
            nxt = out[0]
            ss = float(nxt.get("source_start_s") or 0.0)
            shift = d * float(nxt.get("rate") or 1.0)
            if not nxt.get("hold") and ss >= shift:
                nxt["source_start_s"] = round(ss - shift, 6)
            nxt["duration_s"] = round(float(nxt["duration_s"]) + d, 6)
        else:
            prev = out[i - 1]
            prev["duration_s"] = round(float(prev["duration_s"]) + d, 6)
    return out
