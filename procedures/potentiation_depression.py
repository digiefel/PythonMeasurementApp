"""
Potentiation Depression Procedure - trains of pulses of one sign, then of the other, with a read after every pulse.

The run reads the device once, then repeats Cycles times:

    Potentiation: N pulses at Potentiation Amplitude, each followed by Read Delay at 0 V and a read
    Depression:   N pulses at Depression Amplitude, each followed by Read Delay at 0 V and a read

The pulses of a train are identical, or ramp linearly in amplitude (from Amplitude
to Amplitude Stop) or in width (from Width to Width Stop) over the N pulses. They
are square (Edge Time up, the width at full voltage, Edge Time down) or triangular
(the width is the whole pulse).

The read is one of four kinds, the same for the whole run:

    Low-amplitude pulse: a square or triangular pulse of the height and width given.
    PN pulse: a triangular PN or NP read (procedures/_pulse_waveforms.py).
    C-V: a C-V sweep at every C-V frequency, through the CMU.
    C-f: a C-f sweep at one DC bias, through the CMU.

The pulse reads run in the same WGFMU run as the pulses, so Read Delay is exact.
The C-V and C-f reads need the cabling of CVFatigue: the SCUU outputs into the
From-SMU inputs of the two channels' RSUs, channel 1 on the RSU that CMU-H reaches.
Every pulse is then its own WGFMU run, after which the channels are switched off
and the CMU measures through the same RSUs; the switching adds some milliseconds
to Read Delay.

Files: ``<base>_initial.csv`` for the first read and ``<base>_c<cycle>_P.csv`` and
``<base>_c<cycle>_D.csv`` for the reads of each train, with a Read and a Pulse
column. ``<base>_summary.csv`` lists every read with its pulse amplitude and width
and the number summarize_read gives it.
"""
import numpy as np
from matplotlib import colormaps

from plotting import PlotDef, Curve
from procedures.base import Choice, MeasurementProcedure, ValueList, WGFMUChannel, parameter
from procedures._cmu import (
    CMUCalibration, CV_SWEEP_TYPES, DEFAULT_CORRECTION_FREQUENCIES,
    freq_label, parse_cmu_frequencies, report_cmu_status, resolve_cmu_channel, run_cv_sweep, validate_cv_sweep,
    z_theta_pairs,
)
from procedures._pulse_waveforms import (
    PULSE_SHAPES, REST_S, RESOLUTION, Window,
    configure_wgfmu, duration, execute_and_stream, hold, on_grid, pulse, queue_pattern, time_unit, triangle_read,
)
from instrumentio.codes import B1500_AUTO_RANGE, B1500_CH_ALL, B1500_CMUM_Z_TDEG, B1500_CMUM_Z_TRAD
from instrumentio.constants import (
    B1500_CMU_CHANNELS, B1500_CMU_INTEGRATION_MODES, B1500_CMU_MEASUREMENT_MODES, B1500_CMU_SWEEP_RANGES,
    WGFMU_MEASURE_CURRENT_RANGES, WGFMU_MEASURE_VOLTAGE_RANGES,
)
from instrumentio.descriptors import format_cmu_component_label, get_cmu_mode_components
from si_utils import format_si_compact, parse_si_value

SCHEMES = (('identical', 'Identical pulses'), ('amplitude', 'Amplitude ramp'), ('width', 'Width ramp'))
READ_TYPES = (('pulse', 'Low-amplitude pulse'), ('pn', 'PN pulse'), ('cv', 'C-V'), ('cf', 'C-f'))
PN_ORDERS = (('PN', 'P then N'), ('NP', 'N then P'))
CF_SPACINGS = (('log', 'Logarithmic'), ('linear', 'Linear'))
BRANCH_NAMES = {'I': 'Initial', 'P': 'Potentiation', 'D': 'Depression'}
# The RSU's From-SMU input takes at most ±25 V (B1530A Guide 1-8).
MAX_CMU_BIAS = 25.0
CMU_SECTION = "C-V and C-f timing and calibration"
PULSE_READS = ('pulse', 'pn')


def summarize_read(read_type, data):
    """One number per read: plotted against the read number and saved in the summary CSV.

    read_type is 'pulse', 'pn', 'cv' or 'cf'. data holds numpy arrays of equal length:
    for 'pulse' and 'pn', 'time' (s from the start of the read), 'voltage' (V) and
    'current' (A, as channel 2 measures it, i.e. leaving the device); for 'cv' and
    'cf', 'frequency' (Hz), 'bias' (V), 'primary' and 'monitor' (the two values the
    CMU returns, in the C-V/C-f Meas Output chosen) and 'cp' (F, from Z-Theta modes
    only, otherwise equal to 'primary').

    Return a float. NaN leaves the point out of the plot.
    """
    # TODO: the figure of merit of a read. The raw data are saved whatever this returns.
    return float('nan')


class PotentiationDepressionProcedure(CMUCalibration, MeasurementProcedure):
    NAME = "PotentiationDepression"
    PARAMETERS = (
        parameter('gpib_address', 'GPIB Address', 'GPIB0::17::INSTR', str),
        parameter('channel_1', 'WGFMU Channel 1 (PG Vmeas)', 101, WGFMUChannel,
                  help="Pulse channel. For C-V and C-f reads, its RSU must be the one cabled to CMU-H."),
        parameter('channel_2', 'WGFMU Channel 2 (FastIV Imeas)', 102, WGFMUChannel,
                  help="Current channel. For C-V and C-f reads, its RSU must be the one cabled to CMU-L."),
        parameter('train_scheme', 'Pulse Train', 'identical', Choice(SCHEMES),
                  help="Ramps are linear from the first value to the Stop value over the pulses of a train."),
        parameter('pulse_shape', 'Pulse Shape', 'square', Choice(PULSE_SHAPES)),
        parameter('pulses_per_train', 'Pulses per Train', 20, int,
                  help="Pulses in each potentiation train and in each depression train."),
        parameter('cycles', 'Cycles', 1, int, help="Potentiation-depression repetitions."),
        parameter('pot_amplitude', 'Potentiation Amplitude (V)', 2.0, float),
        parameter('pot_amplitude_stop', 'Potentiation Amplitude Stop (V)', 3.0, float,
                  enabled_when=('train_scheme', 'amplitude')),
        parameter('dep_amplitude', 'Depression Amplitude (V)', -2.0, float),
        parameter('dep_amplitude_stop', 'Depression Amplitude Stop (V)', -3.0, float,
                  enabled_when=('train_scheme', 'amplitude')),
        parameter('pulse_width', 'Pulse Width (s)', 1e-6, float,
                  help="Square: time at full voltage, edges not included. Triangle: the whole pulse."),
        parameter('pulse_width_stop', 'Pulse Width Stop (s)', 1e-5, float, enabled_when=('train_scheme', 'width')),
        parameter('edge_time', 'Edge Time (s)', 70e-9, float,
                  help="Rise and fall time of square pulses, train and read alike. At least 10 ns."),
        parameter('read_delay', 'Read Delay (s)', 1e-6, float,
                  help="Time at 0 V between each pulse and its read."),
        parameter('read_type', 'Read', 'pulse', Choice(READ_TYPES)),
        parameter('read_shape', 'Read Pulse Shape', 'square', Choice(PULSE_SHAPES),
                  enabled_when=('read_type', 'pulse')),
        parameter('read_amplitude', 'Read Pulse Amplitude (V)', 0.1, float, enabled_when=('read_type', 'pulse')),
        parameter('read_width', 'Read Pulse Width (s)', 1e-5, float, enabled_when=('read_type', 'pulse'),
                  help="Square: time at full voltage. Triangle: the whole pulse."),
        parameter('pn_order', 'PN Polarity', 'PN', Choice(PN_ORDERS), enabled_when=('read_type', 'pn')),
        parameter('pn_v_pos', 'PN Vpos (V)', 3.0, float, enabled_when=('read_type', 'pn')),
        parameter('pn_v_neg', 'PN Vneg (V)', -3.0, float, enabled_when=('read_type', 'pn')),
        parameter('pn_frequency', 'PN Frequency (Hz)', 1e4, float, enabled_when=('read_type', 'pn'),
                  help="Sets the ramp rate: the taller pulse lasts one period."),
        parameter('meas_range_1', 'Meas Range Ch1 (V)', WGFMU_MEASURE_VOLTAGE_RANGES[0][0],
                  Choice(WGFMU_MEASURE_VOLTAGE_RANGES, int)),
        parameter('meas_range_2', 'Meas Range Ch2 (I)', WGFMU_MEASURE_CURRENT_RANGES[-1][0],
                  Choice(WGFMU_MEASURE_CURRENT_RANGES, int)),
        parameter('cmu_channel', 'CMU Channel', -1, Choice(B1500_CMU_CHANNELS, int),
                  enabled_when=('read_type', ('cv', 'cf'))),
        parameter('cmu_mode', 'C-V/C-f Meas Output', B1500_CMUM_Z_TDEG, Choice(B1500_CMU_MEASUREMENT_MODES, int),
                  enabled_when=('read_type', ('cv', 'cf')),
                  help="What the CMU returns. Z-Theta modes plot Cp, calculated from Z and Theta."),
        parameter('ac_level_mv', 'AC Level (mV)', 30.0, float, enabled_when=('read_type', ('cv', 'cf'))),
        parameter('cv_sweep_type', 'C-V Sweep Type', 'double', Choice(CV_SWEEP_TYPES, str),
                  enabled_when=('read_type', 'cv')),
        parameter('cv_start_bias', 'C-V Start Bias (V)', -0.5, float, enabled_when=('read_type', 'cv'),
                  help="Butterfly: Vmax."),
        parameter('cv_stop_bias', 'C-V Stop Bias (V)', 0.5, float, enabled_when=('read_type', 'cv'),
                  help="Butterfly: Vmin."),
        parameter('cv_points', 'C-V Points', 21, int, enabled_when=('read_type', 'cv')),
        parameter('cv_frequencies', 'C-V Frequencies', '100k', ValueList, enabled_when=('read_type', 'cv'),
                  help="One sweep per frequency, 1 kHz to 5 MHz. The plot shows the first."),
        parameter('cf_bias', 'C-f Bias (V)', 0.0, float, enabled_when=('read_type', 'cf')),
        parameter('cf_start_frequency', 'C-f Start Frequency (Hz)', '1k', str, enabled_when=('read_type', 'cf'),
                  help="SI prefixes are accepted. 1 kHz to 5 MHz."),
        parameter('cf_stop_frequency', 'C-f Stop Frequency (Hz)', '5M', str, enabled_when=('read_type', 'cf')),
        parameter('cf_points', 'C-f Points', 21, int, enabled_when=('read_type', 'cf')),
        parameter('cf_spacing', 'C-f Spacing', 'log', Choice(CF_SPACINGS, str), enabled_when=('read_type', 'cf')),
        parameter('measurement_range', 'MFCMU Meas Range', B1500_AUTO_RANGE, Choice(B1500_CMU_SWEEP_RANGES, float),
                  section=CMU_SECTION),
        parameter('integration_mode', 'Integration Mode', 0, Choice(B1500_CMU_INTEGRATION_MODES, int),
                  section=CMU_SECTION),
        parameter('integration_value', 'Integration Coefficient (N)', 1, int, section=CMU_SECTION,
                  help="Auto: the CMU averages N times the number of samples the B1500 picks itself, N from 1 to 1023. "
                       "PLC: averaging lasts N power line cycles, 20 ms each at 50 Hz, N from 1 to 100."),
        parameter('hold_time', 'CMU Hold Time (s)', 0.0, float, section=CMU_SECTION,
                  help="Wait at the first bias (C-V) or the bias (C-f) before the first point."),
        parameter('delay_time', 'CMU Delay Time (s)', 0.0, float, section=CMU_SECTION),
        parameter('step_delay', 'CMU Step Delay (s)', 0.0, float, section=CMU_SECTION),
        parameter('require_cmu_calibration', 'Require Calibration', False, bool, section=CMU_SECTION),
    )
    UI_ACTIONS = CMUCalibration.UI_ACTIONS
    CMU_FREQUENCY_FIELDS = ('read_type', 'cv_frequencies', 'cf_start_frequency', 'cf_stop_frequency')

    @classmethod
    def cmu_calibration_frequencies(cls, settings):
        if settings.get('read_type') == 'cf':
            lo, hi = sorted((parse_si_value(str(settings.get('cf_start_frequency', '1k'))),
                             parse_si_value(str(settings.get('cf_stop_frequency', '5M')))))
            if not (1e3 <= lo and hi <= 5e6):
                raise ValueError("C-f frequencies must be within 1 kHz to 5 MHz.")
            return sorted({lo, hi, *(f for f in DEFAULT_CORRECTION_FREQUENCIES if lo < f < hi)})
        return parse_cmu_frequencies(settings.get('cv_frequencies', '100k'))

    def __init__(self, settings, output_root, output_relative, runner, fallback_root=None):
        super().__init__(settings, output_root, output_relative, runner, fallback_root)
        self.cmu_calibration = settings.get("cmu_calibration", {}) or {}
        self.uses_cmu = self.read_type in ('cv', 'cf')
        if self.uses_cmu and runner is not None:
            self.cmu_channel = resolve_cmu_channel(self.settings, self.cmu_channel, self.log)
            self.settings['cmu_channel'] = self.cmu_channel
        self._validate()
        self.edge = on_grid(self.edge_time)

    def _validate(self):
        if self.channel_1 == self.channel_2:
            raise ValueError("WGFMU channels 1 and 2 must differ.")
        if self.pulses_per_train < 1 or self.cycles < 1:
            raise ValueError("Pulses per Train and Cycles must be at least 1.")
        if self.edge_time < RESOLUTION:
            raise ValueError(f"Edge Time must be at least 10 ns, not {format_si_compact(self.edge_time, 3)}s")
        widths = [self.pulse_width] + ([self.pulse_width_stop] if self.train_scheme == 'width' else [])
        if self.read_type == 'pulse':
            widths.append(self.read_width)
        minimum = 2 * RESOLUTION if self.pulse_shape == 'triangle' else 0.0
        if min(widths) < minimum:
            raise ValueError(f"Pulse widths must be at least {format_si_compact(minimum, 3)}s")
        if self.read_delay < 0:
            raise ValueError("Read Delay must not be negative.")
        if self.read_type == 'pn':
            if self.pn_frequency <= 0:
                raise ValueError("PN Frequency must be > 0.")
            if self.pn_v_pos == 0 and self.pn_v_neg == 0:
                raise ValueError("PN Vpos and Vneg are both 0 V.")
        if not self.uses_cmu:
            return
        if not 0.0 <= self.ac_level_mv <= 250.0:
            raise ValueError("AC Level must be between 0 and 250 mV.")
        if self.integration_value < 1:
            raise ValueError("Integration Coefficient must be >= 1.")
        self.cmu_frequencies = self.cmu_calibration_frequencies(self.settings)
        if self.read_type == 'cv':
            validate_cv_sweep(self.cv_sweep_type, self.cv_start_bias, self.cv_stop_bias, self.cv_points)
            biases = (self.cv_start_bias, self.cv_stop_bias)
        else:
            if not 1 <= self.cf_points <= 1001:
                raise ValueError("C-f Points must be 1 to 1001.")
            biases = (self.cf_bias,)
        if max(abs(b) for b in biases) > MAX_CMU_BIAS:
            raise ValueError(f"CMU bias is limited to ±{MAX_CMU_BIAS:g} V by the RSU's From-SMU input.")

    def _pulses(self):
        """Every pulse in run order, as (cycle, branch 'P' or 'D', number in the train, amplitude, width)."""
        n = self.pulses_per_train

        def values(start, stop, ramped):
            return list(np.linspace(start, stop, n)) if ramped else [start] * n

        result = []
        for cycle in range(1, self.cycles + 1):
            for branch, start, stop in (('P', self.pot_amplitude, self.pot_amplitude_stop),
                                        ('D', self.dep_amplitude, self.dep_amplitude_stop)):
                amplitudes = values(start, stop, self.train_scheme == 'amplitude')
                widths = values(self.pulse_width, self.pulse_width_stop, self.train_scheme == 'width')
                result += [(cycle, branch, k + 1, a, on_grid(w)) for k, (a, w) in enumerate(zip(amplitudes, widths))]
        return result

    def _read_vectors(self):
        if self.read_type == 'pulse':
            return pulse(self.read_amplitude, self.read_width, self.read_shape, self.edge)
        return triangle_read(self.pn_order, self.pn_v_pos, self.pn_v_neg, self.pn_frequency)

    def _is_z_theta(self):
        return self.cmu_mode in (B1500_CMUM_Z_TDEG, B1500_CMUM_Z_TRAD)

    def _configure_plot(self, device, reads):
        colors = [colormaps["viridis"](0.8 * k / max(1, len(reads) - 1))[:3] for k in range(len(reads))]
        last = len(reads) - 1
        raw = [Curve(f"raw_{k}", color=colors[k], legend_label=f"read {k}", show_in_legend=k in (0, last))
               for k in range(len(reads))]
        if self.read_type in PULSE_READS:
            scale, unit = time_unit(duration(self._read_vectors()))
            raw_plot = PlotDef("raw", row=0, col=1, title="Reads", xlabel=f"Time from read start ({unit})",
                               ylabels=("Current (mA)",), elements=raw)
        else:
            y_label = "Cp (F)" if self._is_z_theta() else format_cmu_component_label(
                get_cmu_mode_components(self.cmu_mode)[0])
            if self.read_type == 'cv':
                raw_plot = PlotDef("raw", row=0, col=1, title=f"C-V at {freq_label(self.cmu_frequencies[0])}",
                                   xlabel="Bias (V)", ylabels=(y_label,), elements=raw)
            else:
                raw_plot = PlotDef("raw", row=0, col=1, title=f"C-f at {self.cf_bias:g} V",
                                   xlabel="Frequency (Hz)", ylabels=(y_label,), elements=raw,
                                   xscale="log" if self.cf_spacing == 'log' else "linear")
        summary = [Curve(f"sum_{b}", mode="line_scatter", marker="o", marker_size=3, color=f"C{k}",
                         legend_label=BRANCH_NAMES[b]) for k, b in enumerate(('P', 'D', 'I'))]
        self.runner.configure_plot(f'Potentiation Depression - {device.name}', [
            PlotDef("summary", row=0, col=0, title="summarize_read", xlabel="Read", ylabels=("Value",),
                    elements=summary),
            raw_plot,
        ])

    def measure(self, device):
        b1500, wgfmu = self.b1500, self.b1500.wgfmu
        self.check_stop(b1500)
        pulses = self._pulses()
        # Read k follows pulse k; read 0 is the one before any pulse.
        reads = [(0, 'I', 0, '', ''), *pulses]
        self._configure_plot(device, reads)
        self.report_progress(0, len(reads), "Reads")
        read_name = dict(READ_TYPES)[self.read_type]
        self.log(f"Starting Potentiation Depression on {device.name}: {self.cycles} cycles of "
                 f"{self.pulses_per_train} + {self.pulses_per_train} pulses, {len(reads)} reads ({read_name})")

        ts = self.get_run_timestamp()
        base = self.format_filename("PotDep", device.name)
        summary_rows, pending = [], []  # pending: (file name, headers, rows) of the train being read

        def finish_read(k, rows, headers, data):
            """Keep the rows of read k, add its summary point, and save its train once the train is complete."""
            rows = list(rows)
            if not rows:  # nothing measured, e.g. a C-V read in the waveform preview
                return
            cycle, branch, number, amplitude, width = reads[k]
            value = float(summarize_read(self.read_type, data))
            summary_rows.append([k, cycle, BRANCH_NAMES[branch], number, amplitude, width, value])
            if np.isfinite(value):
                self.runner.plot.append_point(f"sum_{branch}", k, value)
            name = f"{base}_initial.csv" if branch == 'I' else f"{base}_c{cycle}_{branch}.csv"
            if pending and pending[0][0] != name:
                flush()
            if not pending:
                pending.append((name, ["Read", "Pulse", *headers], []))
            pending[0][2].extend([k, number, *row] for row in rows)
            self.report_progress(k + 1, len(reads), "Reads")

        def flush():
            if pending:
                name, headers, rows = pending.pop()
                if rows:
                    self.save_data(rows, name, headers, add_timestamp=False)

        try:
            if self.uses_cmu:
                self._measure_with_cmu(reads, ts, finish_read)
            else:
                self._measure_with_pulses(reads, ts, finish_read)
        finally:
            # Also after a stop, so the reads already measured are kept.
            flush()
            if summary_rows:
                self.save_data(summary_rows, f"{base}_summary.csv",
                               ["Read", "Cycle", "Train", "Pulse", "Amplitude_V", "Width_s", "Value"],
                               add_timestamp=False)
                self.save_plot_png(f"{base}_plot.png")
            try:
                wgfmu.clear()
                wgfmu.release()
            except Exception:
                pass
        self.log(f"Potentiation Depression complete: {len(summary_rows)} of {len(reads)} reads")

    def _measure_with_pulses(self, reads, ts, finish_read):
        """Every pulse and pulse read in one WGFMU run, one pattern per train."""
        read = self._read_vectors()
        scale, _ = time_unit(duration(read))
        groups = {}  # (cycle, branch) -> pulses of that train, in order
        for k, (cycle, branch, _, amplitude, width) in enumerate(reads):
            groups.setdefault((cycle, branch), []).append((k, amplitude, width))
        windows = []
        configure_wgfmu(self.wgfmu, self.channel_1, self.channel_2, self.meas_range_1, self.meas_range_2)
        for (cycle, branch), items in groups.items():
            vectors, group_windows = hold(REST_S), []
            for k, amplitude, width in items:
                if branch != 'I':
                    vectors += pulse(amplitude, width, self.pulse_shape, self.edge)
                    vectors += hold(self.read_delay)
                group_windows.append(Window(f"read{k}", duration(vectors), duration(read)))
                vectors += read + hold(REST_S)
            queue_pattern(self.wgfmu, f"POTDEP_c{cycle}{branch}_{ts}", self.channel_1, self.channel_2,
                          vectors, group_windows)
            windows += group_windows

        def on_read(k, samples_v, samples_i):
            t = np.array([s[0] for s in samples_i])
            t -= t[0]
            v = np.array([s[1] for s in samples_v])
            i = np.array([s[1] for s in samples_i])
            self.runner.plot.append_batch({f"raw_{k}": list(zip(t * scale, i * 1e3))})
            finish_read(k, zip(t, v, i), ["Time_s", "Voltage_V", "Current_A"],
                        {'time': t, 'voltage': v, 'current': i})

        execute_and_stream(self, self.channel_1, self.channel_2, [w.points for w in windows], on_read)

    def _measure_with_cmu(self, reads, ts, finish_read):
        """Each pulse in its own WGFMU run, then a C-V or C-f read through the idle RSUs."""
        b1500 = self.b1500
        b1500.reset()
        b1500.set_timeout(10000)
        b1500.enable_error_detect(True)
        # *RST stops the use of the calibration data; switch it back on.
        self.apply_cmu_calibration(b1500)
        statuses = set()
        for k, (cycle, branch, _, amplitude, width) in enumerate(reads):
            if branch != 'I':
                configure_wgfmu(self.wgfmu, self.channel_1, self.channel_2, self.meas_range_1, self.meas_range_2)
                vectors = [*hold(REST_S), *pulse(amplitude, width, self.pulse_shape, self.edge),
                           *hold(max(self.read_delay, REST_S))]
                queue_pattern(self.wgfmu, f"POTDEP_{k}_{ts}", self.channel_1, self.channel_2, vectors)
                execute_and_stream(self, self.channel_1, self.channel_2, [], None)
                # Switched-off channels hand their RSUs back to the From-SMU input, which the CMU uses.
                self.wgfmu.release()
            self._cmu_read(k, statuses, finish_read)

    def _cmu_read(self, k, statuses, finish_read):
        b1500 = self.b1500
        is_degrees = self.cmu_mode == B1500_CMUM_Z_TDEG
        first_freq = self.cmu_frequencies[0]
        rows, cps = [], []

        def record(freq, bias, para1, para2, time_s, s1, s2):
            self.check_stop(b1500)
            cp = z_theta_pairs(para1, para2, freq, is_degrees)["cp"] if self._is_z_theta() else para1
            report_cmu_status(self.runner, self.cmu_channel, statuses, s1, s2)
            rows.append([freq, bias, para1, para2, time_s, s1 | s2])
            cps.append(cp)
            if self.read_type == 'cf':
                self.runner.plot.append_point(f"raw_{k}", freq, cp)
            elif freq == first_freq:
                self.runner.plot.append_point(f"raw_{k}", bias, cp)

        try:
            # CN on the CMU also switches the SCUU outputs to it.
            b1500.set_switch(B1500_CH_ALL, False)
            b1500.set_switch(self.cmu_channel, True)
            b1500.set_cmu_integ(self.integration_mode, self.integration_value)
            if self.read_type == 'cv':
                for freq in self.cmu_frequencies:
                    self.check_stop(b1500)
                    b1500.set_cmu_freq(self.cmu_channel, freq)
                    # Set every time: zero_output (DZ) also sets the AC level to 0.
                    b1500.force_cmu_ac_level(self.cmu_channel, self.ac_level_mv / 1000.0)
                    run_cv_sweep(b1500, self.cmu_channel, self.cmu_mode, self.measurement_range, self.cv_sweep_type,
                                 self.cv_start_bias, self.cv_stop_bias, self.cv_points,
                                 self.hold_time, self.delay_time, self.step_delay,
                                 lambda bias, p1, p2, t, s1, s2, _f=freq: record(_f, bias, p1, p2, t, s1, s2))
            else:
                b1500.force_cmu_ac_level(self.cmu_channel, self.ac_level_mv / 1000.0)
                b1500.stream_cf_sweep(
                    self.cmu_channel, self.cmu_mode, self.measurement_range, self.cf_bias,
                    self.cf_spacing == 'log', parse_si_value(str(self.cf_start_frequency)),
                    parse_si_value(str(self.cf_stop_frequency)), self.cf_points,
                    self.hold_time, self.delay_time, self.step_delay,
                    lambda _, freq, p1, p2, bias_monitor, t, s1, s2: record(freq, self.cf_bias, p1, p2, t, s1, s2))
        finally:
            b1500.zero_output(B1500_CH_ALL)
            b1500.set_switch(B1500_CH_ALL, False)
        primary, monitor = get_cmu_mode_components(self.cmu_mode)
        columns = np.array(rows, dtype=float).reshape(-1, 6).T
        data = dict(zip(('frequency', 'bias', 'primary', 'monitor'), columns[:4]))
        data['cp'] = np.array(cps, dtype=float)
        finish_read(k, rows, ["Frequency_Hz", "Bias_V", format_cmu_component_label(primary),
                              format_cmu_component_label(monitor), "Time_sec", "Status"], data)
