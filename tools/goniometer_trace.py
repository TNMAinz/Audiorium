"""Draw a video as the Analysis page's stereo image, written as an audio file.

Why this exists: the Stereo image card on the Analysis page is a goniometer. It is fed
the mid/side pairs the meter keeps from the output (one pair every four frames, up to
256 a window) and it draws them as one joined path, mid up the vertical axis and side
across the horizontal, fading each canvas a little on every poll. A stereo file can
therefore carry a picture in its two channels, and this writes one: every video frame
becomes a path through that frame's silhouettes, four audio frames per path point, so
the card draws the video while the file plays.

The card is a phosphor scope, not a projector: it fades its canvas by 18 % on every
poll (the panels poll every 20 ms) and draws the newest 16 ms meter window on top.
Two things follow, and they pull against each other.

A trail about 0.2 s long means a held drawing is redrawn several times and looks
bright -- but the panels poll more slowly than the engine publishes, so a hold longer
than one window lands one drawing on one poll and the next on two. At 31.25 fps that
is an uneven 20 / 40 ms cadence, which is visible as judder; at 10.4 fps it is a
visible 80 / 100 ms step. One drawing per 16 ms window is the only rate where every
poll brings a new drawing, so the motion is as smooth as the card can be; the price is
that each line is drawn once (dimmer) and the trail is a short motion blur. Each
drawing is a whole number of windows (exactly 192 points), and `--hold` sets how many:
1 is 62.5 fps and the default, 2 is 31.25, 4 is 15.6, 6 is 10.4.

The card does not draw mid and side to scale. It stretches the mid/side diamond out to
the ring: a sample at (mid, side) is drawn at `92 / peak * (|mid| + |side|)` along its
own direction, where `peak` is the loudest sample of the last 1.2 s, measured from no
less than 0.02. So a point at frame coordinate (u across, w up), with `reach` the radius
the file should draw it at in units of the ring, is written as

    mid  = level * reach * w / (|u| + |w|)
    side = -level * reach * u / (|u| + |w|)

Every drawing is then rescaled so its own loudest sample is exactly the file peak. That
is what makes the trace stable: the card's peak holds the loudest sample for 1.2 s, so
a file with varied levels would shrink after every big frame and creep back; a constant
peak holds one scale, the drawing fills the ring, and the app's playback level changes
nothing above its default. The peak is 0.02 / 0.7: 0.02 is the card's floor and 0.7 the
level playback starts at, so at the default level the card measures exactly its floor.

The picture itself is the boundary between the frame's two tones, not one polarity of
it: a black figure on white and a white figure on black are the same curves, so the
frame is thresholded and every boundary loop is traced. The frame's own edge is padded
with whichever tone its border mostly is, so a background does not draw the frame as a
rectangle while a figure that runs off the frame is still cut by its edge.

    python tools/goniometer_trace.py pv.mp4 "Bad Apple (stereo image).wav" --ffmpeg ffmpeg

The video is decoded by ffmpeg (48 kHz is Symphonia's rate and the file has to be 48 kHz
stereo 16-bit, so nothing resamples it). Frame size and hold are options; the defaults
draw a 200 x 150 frame at 62.5 drawings a second. On the native app the Stereo image
card has to be on a Stereo 2.0 track with the rack bypassed: every other spatial mode
and every enabled processor changes the mid/side pair the card is measuring.
"""

import argparse
import math
import struct
import subprocess
import sys
from array import array

RATE = 48_000
STEP = 4
# The card never measures its ring from a peak below 0.02, and playback starts at 0.7:
# a file at this peak lands exactly on that floor, so its scale is fixed.
CARD_FLOOR = 0.02
PLAYBACK = 0.7
PEAK = CARD_FLOOR / PLAYBACK
# The frame is drawn inside the ring: a 4:3 frame's corners sit on the ring at this
# scale, so a composition that runs to its corners reaches the ring and no further.
CORNERS = 0.8
# One 16 ms meter window is 768 frames, 192 kept pairs: a drawing that fills exactly
# one window is never cut in half by a publish, and the card draws the whole shape.
WINDOW = 768
POINTS = WINDOW // STEP
# Rate is 192 points per meter window, so 62.5 drawings a second at a hold of one.
DRAW_RATE = RATE / WINDOW
MIN_LOOP = 6.0
# 192 points is a line drawing, not a scan: spend them on the shapes that read, not
# on specks. A far-off background shape is dropped rather than joined to the subject
# by a line straight across the card, so only loops near the picture are kept.
MAX_LOOPS = 8
DARK = bytes(1 if value < 128 else 0 for value in range(256))

# Marching squares: for each cell, the crossings the boundary joins, taken from the
# cell's corner (2i, 2j) in doubled frame coordinates. The four crossings are the top
# (1, 0), the right (2, 1), the bottom (1, 2) and the left (0, 1).
SEGMENTS = (
    (),
    (((0, 1), (1, 0)),),
    (((1, 0), (2, 1)),),
    (((0, 1), (2, 1)),),
    (((0, 1), (1, 2)),),
    (((1, 0), (1, 2)),),
    (((1, 0), (2, 1)), ((0, 1), (1, 2))),
    (((2, 1), (1, 2)),),
    (((2, 1), (1, 2)),),
    (((0, 1), (1, 0)), ((2, 1), (1, 2))),
    (((1, 0), (1, 2)),),
    (((0, 1), (1, 2)),),
    (((0, 1), (2, 1)),),
    (((1, 0), (2, 1)),),
    (((0, 1), (1, 0)),),
    (),
)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video', help='the video to draw')
    parser.add_argument('wav', help='the stereo file to write')
    parser.add_argument('--ffmpeg', default='ffmpeg', help='the ffmpeg binary to decode with')
    parser.add_argument('--hold', type=int, default=1,
                        help='16 ms windows each drawing is held for')
    parser.add_argument('--strokes', type=int, default=1,
                        help='outlines drawn in separate windows for one frame (1 joins them)')
    parser.add_argument('--size', default='200x150', help='the frame the contour is traced at')
    parser.add_argument('--peak', type=float, default=PEAK, help='the file peak, 0 to 1')
    options = parser.parse_args(argv)
    if not 1 <= options.hold <= 36:
        raise SystemExit(f'--hold {options.hold}: one window at least, thirty-six at most')
    if not 1 <= options.strokes <= 8:
        raise SystemExit(f'--strokes {options.strokes}: one outline at least, eight at most')
    return options


def frames(video, ffmpeg, fps, width, height):
    """The video's frames as gray bytes, one every `1 / fps` seconds."""
    command = [
        ffmpeg, '-v', 'error', '-i', video,
        '-vf', f'fps={fps:g},scale={width}:{height}:flags=area',
        '-pix_fmt', 'gray', '-f', 'rawvideo', '-',
    ]
    try:
        pipe = subprocess.Popen(command, stdout=subprocess.PIPE)
    except FileNotFoundError:
        raise SystemExit(f'no ffmpeg at {ffmpeg!r}: pass --ffmpeg with the binary that decodes')
    size = width * height
    try:
        while True:
            frame = pipe.stdout.read(size)
            if len(frame) < size:
                return
            yield frame
    finally:
        pipe.stdout.close()
        pipe.wait()


def boundary_loops(gray, width, height):
    """The frame's boundary as drawable paths: closed loops, and the arcs of shapes the
    frame's edge cuts off (drawn open, without the run along the border)."""
    dark = gray.translate(DARK)
    stride = width + 2
    rows = height + 2
    edge = sum(dark[:width]) + sum(dark[-width:])
    edge += sum(dark[row * width] + dark[row * width + width - 1] for row in range(height))
    background = 1 if edge > width + height else 0
    mask = bytearray([background]) * (stride * rows)
    for row in range(height):
        at = (row + 1) * stride + 1
        mask[at:at + width] = dark[row * width:(row + 1) * width]
    segments = []
    links = {}
    for row in range(rows - 1):
        base = row * stride
        under = base + stride
        for column in range(stride - 1):
            case = (
                mask[base + column]
                | mask[base + column + 1] << 1
                | mask[under + column] << 2
                | mask[under + column + 1] << 3
            )
            for first, second in SEGMENTS[case]:
                start = (2 * column + first[0], 2 * row + first[1])
                end = (2 * column + second[0], 2 * row + second[1])
                links.setdefault(start, []).append(len(segments))
                links.setdefault(end, []).append(len(segments))
                segments.append((start, end))
    spent = [False] * len(segments)
    paths = []
    for index, (start, end) in enumerate(segments):
        if spent[index]:
            continue
        spent[index] = True
        loop = [start, end]
        previous = index
        current = end
        while True:
            next_index = None
            for candidate in links[current]:
                if candidate != previous and not spent[candidate]:
                    next_index = candidate
                    break
            if next_index is None:
                break
            spent[next_index] = True
            first, second = segments[next_index]
            current = second if first == current else first
            loop.append(current)
            previous = next_index
        if len(loop) > 2 and loop[-1] == loop[0]:
            loop.pop()
        if len(loop) < 3:
            continue
        # The padded grid is one pixel wider than the frame: the crossings are in the
        # padded mask's coordinates, so the frame's own pixel (x, y) starts at x.
        loop = [(x / 2 - 1.0, y / 2 - 1.0) for x, y in loop]
        # A loop that runs right round the frame is the frame's edge wearing the
        # background's tone, not a shape: drawing it puts a giant empty polygon on
        # the card. A figure that reaches the edge still has its own corners inside.
        if (min(point[0] for point in loop) < 0.5
                and max(point[0] for point in loop) > width - 2.5
                and min(point[1] for point in loop) < 0.5
                and max(point[1] for point in loop) > height - 2.5):
            continue
        # The padded ring is the frame's border. A shape cut by the edge (the moon, a
        # figure walking out of shot) has its boundary run along that border, and those
        # runs are straight lines across the card. They are not part of the shape, so
        # the contour is split at the edge and each inside run is drawn on its own.
        def on_edge(x, y):
            return (x <= -0.5 + 1e-9 or x >= width - 0.5 - 1e-9
                    or y <= -0.5 + 1e-9 or y >= height - 0.5 - 1e-9)

        if not any(on_edge(x, y) for x, y in loop):
            paths.append((loop, True))
            continue
        runs = []
        run = []
        for point in loop:
            if on_edge(*point):
                if len(run) >= 2:
                    runs.append(run)
                run = []
            else:
                run.append(point)
        if len(run) >= 2:
            runs.append(run)
        # The contour was started at loop[0]; if that point is inside the frame the
        # last run and the first one are the same run, split at the start.
        if runs and not on_edge(*loop[0]):
            runs[0] = runs[-1] + runs[0]
            runs.pop()
        paths.extend((run, False) for run in runs)
    return paths


def perimeter(points):
    total = 0.0
    for index, point in enumerate(points):
        previous = points[index - 1]
        total += math.hypot(point[0] - previous[0], point[1] - previous[1])
    return total


def chord_distance(point, first, second):
    across = second[0] - first[0]
    up = second[1] - first[1]
    length = math.hypot(across, up)
    if length == 0.0:
        return math.hypot(point[0] - first[0], point[1] - first[1])
    return abs((point[0] - first[0]) * up - (point[1] - first[1]) * across) / length


def splits(points, first, second):
    """Douglas-Peucker's own order: every vertex the chord can be broken at, with the distance
    that puts it there. The card keeps what it can afford, so the list is the ranking."""
    found = []
    stack = [(first, second)]
    while stack:
        low, high = stack.pop()
        if high - low < 2:
            continue
        span = points[low:high + 1]
        best = -1.0
        at = None
        for index in range(1, len(span) - 1):
            distance = chord_distance(span[index], span[0], span[-1])
            if distance > best:
                best = distance
                at = low + index
        # A straight run splits nowhere: the chord already holds every point of it, and
        # splitting it again would be the same interval for ever.
        if at is None or best <= 1e-9:
            continue
        found.append((best, at))
        stack.append((low, at))
        stack.append((at, high))
    return found


def anchors(points):
    """The loop's own two ends: a closed curve is split at its farthest pair, taken from the
    point nearest its own centre, then each half is simplified along its chord."""
    across = sum(point[0] for point in points) / len(points)
    up = sum(point[1] for point in points) / len(points)
    origin = min(range(len(points)), key=lambda index: (points[index][0] - across) ** 2 + (points[index][1] - up) ** 2)
    far = max(
        range(len(points)),
        key=lambda index: (points[index][0] - points[origin][0]) ** 2 + (points[index][1] - points[origin][1]) ** 2,
    )
    return min(origin, far), max(origin, far)



def half(points, start, end):
    """The loop's points from `start` to `end`, travelling forward and wrapping once."""
    count = len(points)
    indices = []
    index = start
    while True:
        indices.append(index)
        if index == end:
            break
        index = (index + 1) % count
    return indices


def detail(points):
    """How much outline a path holds: the splits a one-pixel simplification needs. A
    smooth arc is a few; a figure with limbs and hair is many. The card draws one subject
    and its holes, and this is what tells which loop is the subject."""
    return sum(1 for distance, _ in splits(points + [points[0]], 0, len(points)) if distance > 1.0)


def bounds(points):
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return min(xs), min(ys), max(xs), max(ys)


def select_paths(gray, width, height):
    """The subject's own outlines: the loop with the most detail, then whatever sits
    inside it -- the holes between its limbs and behind its arms, which are what make
    it a figure rather than a blob. A background shape beside it (the moon, a wall) is
    left out, because joining it would draw a line straight across the card."""
    paths = [path for path in boundary_loops(gray, width, height) if perimeter(path[0]) >= MIN_LOOP]
    if not paths:
        return []
    paths.sort(key=lambda path: detail(path[0]), reverse=True)
    outer = bounds(paths[0][0])
    margin = 0.02 * width
    kept = [paths[0]]
    for path in paths[1:]:
        if len(kept) >= MAX_LOOPS:
            break
        box = bounds(path[0])
        if (box[0] >= outer[0] - margin and box[1] >= outer[1] - margin
                and box[2] <= outer[2] + margin and box[3] <= outer[3] + margin):
            kept.append(path)
    return kept


def complete(points, slots):
    """Exactly one point for every kept sample: a path with less detail than its slots
    holds still rather than being stretched, and one with more is trimmed."""
    if len(points) > slots:
        del points[slots:]
    while len(points) < slots:
        longest = 0
        at = 0
        for index in range(len(points) - 1):
            distance = (points[index + 1][0] - points[index][0]) ** 2 + (points[index + 1][1] - points[index][1]) ** 2
            if distance > longest:
                longest = distance
                at = index
        first = points[at]
        second = points[at + 1]
        points.insert(at + 1, ((first[0] + second[0]) / 2, (first[1] + second[1]) / 2))
    return points


def frame_path(gray, width, height, slots, previous=None):
    """One frame's own path through its silhouettes, exactly `slots` points long, started
    as near as it can be to where the frame before it finished."""
    paths = select_paths(gray, width, height)
    if not paths:
        # A frame with no shape is silence: the centre is (mid, side) = (0, 0), which the
        # card draws as nothing. (0, 0) is the frame's top-left corner, not its centre.
        return [(width / 2.0, height / 2.0)] * slots
    # Every split the simplifier could take, ranked by how much of the shape it holds, so
    # the card's 192 points are the most useful ones rather than an even thinning. A closed
    # loop is ranked along both halves from its own anchors; an open arc along itself.
    pool = []
    ends = []
    for index, (points, closed) in enumerate(paths):
        if closed:
            start, end = anchors(points)
            ends.append((start, end))
            for low, high in ((start, end), (end, start)):
                indices = half(points, low, high)
                for distance, at in splits([points[item] for item in indices], 0, len(indices) - 1):
                    pool.append((distance, index, indices[at]))
        else:
            ends.append((0, len(points) - 1))
            for distance, at in splits(points, 0, len(points) - 1):
                pool.append((distance, index, at))
    # Each path keeps its two ends (and a closed one its closing point); the rest of the
    # budget goes to the highest-ranked splits anywhere in the frame.
    closed_count = sum(1 for _, closed in paths if closed)
    budget = max(0, slots - 2 * len(paths) - closed_count)
    pool.sort(key=lambda item: item[0], reverse=True)
    chosen = {index: set() for index in range(len(paths))}
    for distance, index, at in pool[:budget]:
        chosen[index].add(at)
    kept = []
    for index, (points, closed) in enumerate(paths):
        start, end = ends[index]
        chosen[index].update((start, end))
        if closed:
            order = [(start + step) % len(points) for step in range(len(points))]
        else:
            order = list(range(len(points)))
        kept.append([points[item] for item in order if item in chosen[index]])
    # The paths are joined nearest end to nearest end, so the jump from one part of the
    # shape to the next is as short as the picture allows. The first of them starts
    # where the frame before finished: a picture cut to a new shape draws one line
    # across the card, and starting near the last point keeps that line short.
    current = previous if previous else kept[0][0]
    remaining = list(range(len(kept)))
    joined = []
    while remaining:
        best = None
        for index in remaining:
            path = kept[index]
            if paths[index][1]:
                options = ((at, path[at:] + path[:at]) for at in range(len(path)))
            else:
                options = ((0, path), (0, path[::-1]))
            for _, drawn in options:
                first = drawn[0]
                distance = (first[0] - current[0]) ** 2 + (first[1] - current[1]) ** 2
                if best is None or distance < best[0]:
                    best = (distance, index, drawn)
        _, index, drawn = best
        joined.append((drawn, paths[index][1]))
        current = drawn[-1]
        remaining.remove(index)
    vertices = []
    for drawn, closed in joined:
        vertices.extend(drawn)
        if closed:
            vertices.append(drawn[0])
    return complete(vertices, slots)


def simplify(points, closed, slots):
    """One loop or arc, thinned to at most `slots` points with both its ends kept."""
    if closed:
        start, end = anchors(points)
        pool = []
        for low, high in ((start, end), (end, start)):
            indices = half(points, low, high)
            for distance, at in splits([points[index] for index in indices], 0, len(indices) - 1):
                pool.append((distance, indices[at]))
        keep = {start, end}
    else:
        pool = splits(points, 0, len(points) - 1)
        keep = {0, len(points) - 1}
    pool.sort(key=lambda item: item[0], reverse=True)
    room = slots - len(keep) - (1 if closed else 0)
    for distance, index in pool[:max(0, room)]:
        keep.add(index)
    if closed:
        order = [(start + step) % len(points) for step in range(len(points))]
    else:
        order = list(range(len(points)))
    drawn = [points[index] for index in order if index in keep]
    if closed:
        drawn.append(drawn[0])
    return drawn


def frame_parts(gray, width, height, slots):
    """One drawing per outline: the subject, then each hole, every one of them with the
    whole point budget instead of sharing it with the others."""
    return [complete(simplify(points, closed, slots), slots)
            for points, closed in select_paths(gray, width, height)]


def draw(points, width, height, peak):
    """The mid/side pair each point is drawn at by the card's own diamond."""
    values = []
    for x, y in points:
        across = CORNERS * (x / width * 2 - 1.0)
        # The frame's rows run down; the card's vertical runs up.
        up = -CORNERS * (height / width) * (y / height * 2 - 1.0)
        reach = math.hypot(across, up)
        if reach == 0.0:
            values.append((0.0, 0.0))
            continue
        scale = peak * reach / (abs(across) + abs(up))
        values.append((scale * up, -scale * across))
    return values


def write_drawing(output, vertices, width, height, options):
    """Encode one path as `hold` meter windows; true when it drew something."""
    values = draw(vertices, width, height, options.peak)
    # Every drawing reaching the same sample peak is what keeps the card's 1.2 s peak
    # hold from changing its scale: the trace is one size, and the drawing fills the
    # ring instead of sitting inside it whenever it is a quiet one.
    loudest = max((abs(mid + side) for mid, side in values), default=0.0)
    loudest = max(loudest, max((abs(mid - side) for mid, side in values), default=0.0))
    voiced = loudest > 1e-6
    if voiced:
        factor = options.peak / loudest
        values = [(mid * factor, side * factor) for mid, side in values]
    samples = array('h')
    count = len(values)
    for index, (mid, side) in enumerate(values):
        left = mid + side
        right = mid - side
        following = values[index + 1] if index + 1 < count else values[index]
        ahead_left = following[0] + following[1]
        ahead_right = following[0] - following[1]
        for step in range(STEP):
            part = step / STEP
            samples.append(round((left + (ahead_left - left) * part) * 32767))
            samples.append(round((right + (ahead_right - right) * part) * 32767))
    if sys.byteorder != 'little':
        samples.byteswap()
    block = samples.tobytes()
    for _ in range(options.hold):
        output.write(block)
    return voiced


def header(data):
    block = RATE * 4
    return (
        b'RIFF' + struct.pack('<I', 36 + data) + b'WAVE'
        + b'fmt ' + struct.pack('<IHHIIHH', 16, 1, 2, RATE, block, 4, 16)
        + b'data' + struct.pack('<I', data)
    )


def main(argv):
    options = parse(argv)
    try:
        width, height = (int(part) for part in options.size.lower().split('x'))
    except ValueError:
        raise SystemExit(f'--size wants WIDTHxHEIGHT, not {options.size}')
    rate = DRAW_RATE / (options.hold * options.strokes)
    frames_drawn = 0
    longest = 0
    shortest = POINTS
    voiced = False
    with open(options.wav, 'wb') as output:
        output.write(header(0))
        previous = None
        last_frame = None
        last_blocks = None
        for gray in frames(options.video, options.ffmpeg, rate, width, height):
            # Two samples of a still scene are the same picture: trace it once.
            if gray == last_frame:
                blocks = last_blocks
            elif options.strokes > 1:
                # One outline per window: each gets the whole point budget and there is no
                # jump from one shape to the next, at the cost of a frame every `strokes`
                # windows. No outline becomes silence.
                parts = frame_parts(gray, width, height, POINTS)
                if not parts:
                    parts = [[(width / 2.0, height / 2.0)] * POINTS]
                blocks = [parts[index % len(parts)] for index in range(options.strokes)]
                last_frame = gray
                last_blocks = blocks
            else:
                blocks = [frame_path(gray, width, height, POINTS, previous)]
                last_frame = gray
                last_blocks = blocks
            previous = blocks[-1][-1]
            for vertices in blocks:
                if write_drawing(output, vertices, width, height, options):
                    voiced = True
            frames_drawn += 1
            longest = max(longest, max(len(block) for block in blocks))
            shortest = min(shortest, min(len(block) for block in blocks))
        data = frames_drawn * options.strokes * options.hold * WINDOW * 2 * 2
        output.seek(0)
        output.write(header(data))
    seconds = data / (RATE * 4)
    print(f'{options.wav}: {frames_drawn} frames, {seconds:.2f} s, {rate:g} fps, '
          f'{options.strokes} stroke(s) a frame held {options.hold} window(s)')
    level = f'{20 * math.log10(options.peak):.1f} dBFS' if voiced else 'silent'
    print(f'  peak {level} on every drawing, {shortest} to {longest} points')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
