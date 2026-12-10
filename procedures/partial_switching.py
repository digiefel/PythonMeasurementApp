"""
Partial Switching Procedure - a read, a write pulse of chosen height and width, and a second read.

Each combination plays this on WGFMU channel 1, with channel 2 at 0 V measuring the current:

    Pre-read -> Wait Before Write -> Write pulse -> Wait After Write -> Post-read

The pre-read brings the device from whatever state it is in to a known one. PN,
PUND and NPN all end with a pulse to Vneg, so after any of them the device is in
the negative state. The pre-read can be switched off ("None").

The write pulse is square (Edge Time up, the width at full voltage, Edge Time down)
or triangular (the width is the whole pulse). A positive write pulse switches part
of the polarization towards positive; how much depends on its height and width.

The post-read measures how much. Its first pulse meets the state the write pulse
left: with NPN the first N pulse switches back exactly what the write pulse
switched; with PN or PUND the first P pulse switches what the write pulse did not.
The rest of the read is a full loop and serves as the reference.

Reads are triangular, with the same ramp rate on every pulse: the tallest pulse
lasts one period at the read frequency (see procedures/_pulse_waveforms.py).
Write Amplitude, Write Width and the two waits take lists; the run measures every
combination, each with its own pre-read. The last field in the form varies fastest.

Each combination is saved as its own CSV, numbered in run order and named after
the value of every field that has more than one, e.g. ``<base>_003_Vw2.5_tw1u.csv``.
Its rows are the Pre, Write and Post samples; Time_s counts from the start of each
segment.
"""
import itertools

import numpy as np

from plotting import PlotDef, Curve
from procedures.base import Choice, MeasurementProcedure, ValueList, WGFMUChannel, parameter
from procedures._pulse_waveforms import (
    HEADERS, PULSE_SHAPES, READ_CHOICES, REST_S, RESOLUTION, Window,
    configure_wgfmu, duration, execute_and_stream, hold, on_grid, pulse, queue_pattern, time_unit, triangle_read,
)
from instrumentio.constants import WGFMU_MEASURE_CURRENT_RANGES, WGFMU_MEASURE_VOLTAGE_RANGES
from si_utils import format_si_compact, parse_si_list

# Swept fields in form order, with the short name used in file names and legends.
SWEPT = (('write_amplitude', 'Vw'), ('write_width', 'tw'), ('wait_before', 'tb'), ('wait_after', 'ta'))
TIME_FIELDS = ('write_width', 'wait_before', 'wait_after')
SEGMENTS = ('Pre', 'Write', 'Post')


class PartialSwitchingProcedure(MeasurementProcedure):
    NAME = "PartialSwitching"
    PARAMETERS = (
        parameter('gpib_address', 'GPIB Address', 'GPIB0::17::INSTR', str),
        parameter('channel_1', 'WGFMU Channel 1 (PG Vmeas)', 101, WGFMUChannel),
        parameter('channel_2', 'WGFMU Channel 2 (FastIV Imeas)', 102, WGFMUChannel),
        parameter('pre_read', 'Pre-read', 'NPN', Choice((('none', 'None'), *READ_CHOICES)),
                  help="Brings the device to a known state before the write pulse. All three end in the negative state."),
        parameter('post_read', 'Post-read', 'NPN', Choice(READ_CHOICES),
                  help="Its first pulse measures the state the write pulse left."),
        parameter('read_v_pos', 'Read Vpos (V)', 3.0, float, help="Height of the P pulses of both reads."),
        parameter('read_v_neg', 'Read Vneg (V)', -3.0, float, help="Height of the N pulses of both reads."),
        parameter('read_frequency', 'Read Frequency (Hz)', 1e4, float,
                  help="Sets the ramp rate of the reads: the tallest pulse lasts one period."),
        parameter('pund_gap', 'PUND Gap (periods)', 0.2, float,
                  help="Time at 0 V between the pulses of a PUND read, as a fraction of the read period."),
        parameter('write_shape', 'Write Pulse Shape', 'square', Choice(PULSE_SHAPES)),
        parameter('write_amplitude', 'Write Amplitude (V)', '1, 1.5, 2, 2.5, 3', ValueList),
        parameter('write_width', 'Write Width (s)', '1u', ValueList,
                  help="Square: time at full voltage, edges not included. Triangle: the whole pulse."),
        parameter('edge_time', 'Write Edge Time (s)', 70e-9, float, enabled_when=('write_shape', 'square'),
                  help="Rise and fall time of a square write pulse. At least 10 ns."),
        parameter('wait_before', 'Wait Before Write (s)', '1u', ValueList,
                  help="Time at 0 V between the end of the pre-read and the write pulse."),
        parameter('wait_after', 'Wait After Write (s)', '1u', ValueList,
                  help="Time at 0 V between the write pulse and the post-read."),
        parameter('meas_range_1', 'Meas Range Ch1 (V)', WGFMU_MEASURE_VOLTAGE_RANGES[0][0],
                  Choice(WGFMU_MEASURE_VOLTAGE_RANGES, int)),
        parameter('meas_range_2', 'Meas Range Ch2 (I)', WGFMU_MEASURE_CURRENT_RANGES[-1][0],
                  Choice(WGFMU_MEASURE_CURRENT_RANGES, int)),
    )

    def __init__(self, settings, output_root, output_relative, runner, fallback_root=None):
        super().__init__(settings, output_root, output_relative, runner, fallback_root)
        labels = {p.key: p.label for p in self.PARAMETERS}
        lists = {}
        for key, _ in SWEPT:
            values = parse_si_list(str(getattr(self, key)))
            if not values:
                raise ValueError(f"{labels[key]} needs at least one value")
            if key in TIME_FIELDS:
                if min(values) < 0:
                    raise ValueError(f"{labels[key]} must not be negative")
                values = [on_grid(v) for v in values]
            lists[key] = values
        if self.read_frequency <= 0:
            raise ValueError("Read Frequency must be > 0")
        if self.pund_gap < 0:
            raise ValueError("PUND Gap must be >= 0")
        if self.write_shape == 'square' and self.edge_time < RESOLUTION:
            raise ValueError(f"Write Edge Time must be at least 10 ns, not {format_si_compact(self.edge_time, 3)}s")
        if self.write_shape == 'triangle' and min(lists['write_width']) < 2 * RESOLUTION:
            raise ValueError("A triangular write pulse needs a width of at least 20 ns")
        self.edge = on_grid(self.edge_time)
        self.reads = {name: triangle_read(kind, self.read_v_pos, self.read_v_neg, self.read_frequency, self.pund_gap)
                      for name, kind in (('Pre', self.pre_read), ('Post', self.post_read)) if kind != 'none'}
        self.combinations = [dict(zip(lists, values)) for values in itertools.product(*lists.values())]
        self.swept = [(key, tag) for key, tag in SWEPT if len(lists[key]) > 1]

    def _build_combination(self, c):
        """Channel-1 vectors of one combination, and the windows it measures."""
        vectors, windows = hold(REST_S), []

        def measured(name, piece):
            windows.append(Window(name, duration(vectors), duration(piece)))
            vectors.extend(piece)

        if 'Pre' in self.reads:
            measured('Pre', self.reads['Pre'])
        vectors.extend(hold(c['wait_before']))
        measured('Write', pulse(c['write_amplitude'], c['write_width'], self.write_shape, self.edge))
        vectors.extend(hold(c['wait_after']))
        measured('Post', self.reads['Post'])
        vectors.extend(hold(REST_S))
        return vectors, windows

    def _label(self, c):
        return ", ".join(f"{tag}={format_si_compact(c[key], 4)}" for key, tag in self.swept)

    def measure(self, device):
        b1500, wgfmu = self.b1500, self.b1500.wgfmu
        self.check_stop(b1500)
        built = [self._build_combination(c) for c in self.combinations]
        scale, unit = time_unit(duration(self.reads['Post']))

        reads, loops = [], []
        for index, c in enumerate(self.combinations):
            color = f'C{index % 10}'
            # Legend entries for the first and last combination only, so long sweeps stay readable.
            legend = index in (0, len(self.combinations) - 1) and bool(self.swept)
            reads.append(Curve(f"post_{index}", color=color, legend_label=self._label(c), show_in_legend=legend))
            if 'Pre' in self.reads:
                reads.append(Curve(f"pre_{index}", color=color, line_style="dash", show_in_legend=False))
            loops.append(Curve(f"qv_{index}", color=color, legend_label=self._label(c), show_in_legend=legend))
        self.runner.configure_plot(f'Partial Switching - {device.name}', [
            PlotDef("reads", row=0, col=0, title="Post-read (solid), pre-read (dashed)",
                    xlabel=f"Time from read start ({unit})", ylabels=("Current (mA)",), elements=reads),
            PlotDef("qv", row=0, col=1, title="Post-read Q-V",
                    xlabel="Voltage (V)", ylabels=("Charge (nC)",), elements=loops),
        ])
        total_s = sum(duration(v) for v, _ in built)
        self.log(f"Starting Partial Switching on {device.name}: {len(built)} combinations, "
                 f"about {format_si_compact(total_s, 3)}s of pulses")
        self.report_progress(0, len(built), "Combinations measured")

        ts = self.get_run_timestamp()
        base = self.format_filename("PartialSwitching", device.name)

        def save(index, samples_v, samples_i):
            _, windows = built[index]
            rows, first = [], 0
            for w in windows:
                span = slice(first, first + w.points)
                first += w.points
                t0 = samples_v[span][0][0]
                rows += [[w.name, t - t0, v, i] for (t, v), (_, i) in zip(samples_v[span], samples_i[span])]
                if w.name in ('Pre', 'Post'):
                    t = np.array([s[0] for s in samples_i[span]]) - t0
                    v = np.array([s[1] for s in samples_v[span]])
                    i = np.array([s[1] for s in samples_i[span]])
                    data = {f"{w.name.lower()}_{index}": list(zip(t * scale, i * 1e3))}
                    if w.name == 'Post':
                        # Channel 2 sees the current leaving the device, hence the minus sign.
                        data[f"qv_{index}"] = list(zip(v, -np.cumsum(i) * w.interval * 1e9))
                    self.runner.plot.append_batch(data)
            tags = "".join(f"_{tag}{format_si_compact(self.combinations[index][key], 4)}" for key, tag in self.swept)
            self.save_data(rows, f"{base}_{index:03d}{tags}.csv", HEADERS, add_timestamp=False)
            self.report_progress(index + 1, len(built), "Combinations measured")

        try:
            configure_wgfmu(wgfmu, self.channel_1, self.channel_2, self.meas_range_1, self.meas_range_2)
            for index, (vectors, windows) in enumerate(built):
                queue_pattern(wgfmu, f"PARTSW_{index}_{ts}", self.channel_1, self.channel_2, vectors, windows)
            done = execute_and_stream(self, self.channel_1, self.channel_2,
                                      [sum(w.points for w in windows) for _, windows in built], save)
            if done:
                self.save_plot_png(f"{base}_plot.png")
            self.log(f"Partial Switching complete: {done} of {len(built)} combinations saved as separate files")
        finally:
            try:
                wgfmu.clear()
                wgfmu.release()
            except Exception:
                pass
