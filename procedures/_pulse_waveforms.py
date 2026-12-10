"""Waveform pieces and WGFMU plumbing shared by PartialSwitching and PotentiationDepression.

A waveform is a list of (dt, voltage) vectors, as WGFMU_addVector takes them: the
channel moves linearly to ``voltage`` over ``dt`` seconds. Every piece built here
starts and ends at 0 V, so pieces can be joined in any order.

Reads are triangular pulses joined without a pause, except PUND, which has a gap
at 0 V between its pulses. All ramps of one read have the same slope: the tallest
pulse ramps up for half a period and down for half a period, so at the read
frequency it lasts exactly one period, and a lower pulse is shorter in proportion.
The sign tuples in READ_SIGNS say which pulses a read has; +1 is a pulse to Vpos,
-1 a pulse to Vneg.

None of the reads begins with a preset pulse. A read therefore measures the state
the device is in when it starts, and does not first erase it. PN, PUND and NPN all
end with a pulse to Vneg, so they all leave the device in the same state.
"""
import time

import numpy as np

from instrumentio.codes import (
    WGFMU_FORCE_VOLTAGE_RANGE_AUTO,
    WGFMU_MEASURE_ENABLED_ENABLE,
    WGFMU_MEASURE_EVENT_DATA_AVERAGED,
    WGFMU_MEASURE_MODE_CURRENT,
    WGFMU_MEASURE_MODE_VOLTAGE,
    WGFMU_OPERATION_MODE_FASTIV,
    WGFMU_OPERATION_MODE_PG,
)

RESOLUTION = 1e-8  # WGFMU timing resolution and shortest sample interval
# The WGFMU caps one vector at about 10995 s, so longer holds are split into pieces.
MAX_VECTOR_S = 1e4
# 0 V at the start and end of every pattern, so each one starts and ends at rest.
REST_S = 1e-6
STATUS_COMPLETED = 10000
# A measured window is cut into about this many samples.
SAMPLES_PER_WINDOW = 1000

READ_SIGNS = {
    'PN': (1, -1),
    'NP': (-1, 1),
    'PUND': (1, 1, -1, -1),
    'NPN': (-1, 1, -1),
}
READ_CHOICES = (('PN', 'PN'), ('PUND', 'PUND'), ('NPN', 'NPN'))
PULSE_SHAPES = (('square', 'Square'), ('triangle', 'Triangle'))
HEADERS = ["Segment", "Time_s", "Voltage_V", "Current_A"]


def on_grid(t):
    """t rounded to the WGFMU's 10 ns grid."""
    return round(t / RESOLUTION) * RESOLUTION


def duration(vectors):
    return sum(dt for dt, _ in vectors)


def hold(duration_s, level=0.0):
    """Stay at level for duration_s, in vectors short enough for the WGFMU.

    The channel must already be at level: a vector ramps from the previous voltage.
    """
    vectors, left = [], on_grid(duration_s)
    while left > RESOLUTION / 2:
        piece = min(MAX_VECTOR_S, left)
        vectors.append((piece, level))
        left -= piece
    return vectors


def triangle_read(kind, v_pos, v_neg, frequency, gap_periods=0.0):
    """A read of the given kind ('PN', 'NP', 'PUND' or 'NPN'), from 0 V back to 0 V.

    gap_periods is the time at 0 V between pulses, in periods of the read
    frequency. It applies to PUND only; the other reads run their pulses back to back.
    """
    signs = READ_SIGNS[kind]
    levels = [v_pos if s > 0 else v_neg for s in signs]
    vmax = max(abs(level) for level in levels)
    if vmax == 0:
        raise ValueError(f"{kind} read: Vpos and Vneg are both 0 V")
    period = 1.0 / frequency
    gap = gap_periods * period if kind == 'PUND' else 0.0
    vectors = []
    for k, level in enumerate(levels):
        if k:
            vectors += hold(gap)
        ramp = max(RESOLUTION, on_grid(0.5 * period * abs(level) / vmax))
        vectors += [(ramp, level), (ramp, 0.0)]
    return vectors


def pulse(amplitude, width, shape, edge):
    """One pulse from 0 V to amplitude and back.

    Square: one edge up, width at amplitude, one edge down; width is the time at
    full voltage. Triangle: up for width/2 and down for width/2; width is the whole pulse.
    """
    if shape == 'square':
        return [(edge, amplitude), *hold(width, amplitude), (edge, 0.0)]
    half = max(RESOLUTION, on_grid(width / 2))
    return [(half, amplitude), (half, 0.0)]


class Window:
    """A measured stretch of a pattern: name, start time in the pattern, length and sample interval."""

    def __init__(self, name, start, length):
        self.name = name
        self.start = start
        self.interval = max(RESOLUTION, on_grid(length / SAMPLES_PER_WINDOW))
        # Rounded down, so a window never reaches into the next one.
        self.points = max(1, int(length / self.interval + 1e-9))


def configure_wgfmu(wgfmu, channel_1, channel_2, voltage_range, current_range):
    """Channel 1 forces the waveform and measures voltage; channel 2 holds 0 V and measures current."""
    wgfmu.clear()
    for channel, mode, measure in ((channel_1, WGFMU_OPERATION_MODE_PG, WGFMU_MEASURE_MODE_VOLTAGE),
                                   (channel_2, WGFMU_OPERATION_MODE_FASTIV, WGFMU_MEASURE_MODE_CURRENT)):
        wgfmu.connect(channel)
        wgfmu.set_operation_mode(channel, mode)
        wgfmu.set_force_voltage_range(channel, WGFMU_FORCE_VOLTAGE_RANGE_AUTO)
        wgfmu.set_measure_mode(channel, measure)
        wgfmu.set_measure_enabled(channel, WGFMU_MEASURE_ENABLED_ENABLE)
    wgfmu.set_measure_voltage_range(channel_1, voltage_range)
    wgfmu.set_measure_current_range(channel_2, current_range)


def queue_pattern(wgfmu, name, channel_1, channel_2, vectors, windows=()):
    """Queue one pattern on both channels: the vectors on channel 1, 0 V on channel 2, both measuring the windows."""
    for channel, suffix, levels in ((channel_1, 'PG', [v for _, v in vectors]),
                                    (channel_2, 'IV', [0.0] * len(vectors))):
        pattern = f"{name}_{suffix}"
        wgfmu.create_pattern(pattern, 0.0)
        for (dt, _), level in zip(vectors, levels):
            if dt > 0:
                wgfmu.add_vector(pattern, dt, level)
        for w in windows:
            wgfmu.set_measure_event(pattern, w.name, w.start, w.points, w.interval, w.interval,
                                    WGFMU_MEASURE_EVENT_DATA_AVERAGED)
        wgfmu.add_sequence(channel, pattern, 1.0)


def execute_and_stream(proc, channel_1, channel_2, block_points, on_block):
    """Run the queued sequences and hand over the samples block by block, as each block completes.

    block_points: the number of points of each block, in run order (a block is
    whatever the caller saves at once, e.g. one combination or one read).
    on_block(index, samples_v, samples_i) gets lists of (time_s, value) pairs.
    Returns the number of blocks handed over.
    """
    b1500, wgfmu = proc.b1500, proc.b1500.wgfmu
    ends = np.cumsum(block_points, dtype=int)
    expected = int(ends[-1]) if len(ends) else 0
    proc.check_stop(b1500)
    wgfmu.execute()
    samples_v, samples_i, done = [], [], 0
    while True:
        proc.check_stop(b1500)
        status, _, _ = wgfmu.get_status()
        if expected:
            measured_1, _ = wgfmu.get_measure_value_size(channel_1)
            measured_2, _ = wgfmu.get_measure_value_size(channel_2)
            available = min(measured_1, measured_2, expected)
            if available > len(samples_v):
                start = len(samples_v)
                samples_v += wgfmu.read_chunk(channel_1, start, available - start)
                samples_i += wgfmu.read_chunk(channel_2, start, available - start)
            while done < len(ends) and ends[done] <= len(samples_v):
                first = int(ends[done - 1]) if done else 0
                on_block(done, samples_v[first:ends[done]], samples_i[first:ends[done]])
                done += 1
        # Status was read before fetching, so a completed run has no samples left to read.
        if status == STATUS_COMPLETED:
            break
        time.sleep(0.05)
    if done < len(ends):
        proc.log(f"Warning: only {done} of {len(ends)} blocks were measured "
                 f"({len(samples_v)}/{expected} samples).")
    return done


def time_unit(seconds):
    """Scale and unit for plotting times of about this length."""
    return (1e3, 'ms') if seconds >= 1e-3 else (1e6, 'µs')
