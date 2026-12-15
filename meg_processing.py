#!/opt/homebrew/anaconda3/envs/kit2fiff/bin/python
"""
meg_processing.py
=================
Full MEG preprocessing and exploratory ERF plotting pipeline following the NELLAB Wiki:
  https://www.pophristic.com/wiki/docs/Preprocessing/Preprocessing.html

Pipeline stages (in NELLAB Wiki order):
  1. Load raw `.fif` data & mark bad channels (prior to ICA)
  2. Temporal filtering (1-40 Hz FIR bandpass + PSD plot)
  3. ICA (FastICA, n_components=0.95, reject=5e-12 T; caches *-ica.fif)
  4. Spatial filtering (interpolate bad channels after ICA; optional PCA check)
  5. Event decoding (MISC 001-007 7-bit Stimulus 1 triggers) & Epoching
     (tmin=-0.2, tmax=0.8, baseline=(-0.2, 0.0), reject={'mag': 3e-12})
  6. Exploratory ERF plots (grand-average plot_joint, 2x2x2 factors, 8 conditions, localizers)

Usage:
  conda activate kit2fiff
  python meg_processing.py --no-show
  python meg_processing.py --interactive-ica
  python meg_processing.py --ica-exclude 0 2 --no-show
"""

import argparse
from pathlib import Path

import matplotlib.pyplot as plt
import mne
import numpy as np


REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_MEG_RESULT_DIR = REPO_ROOT / "meg_result"
DEFAULT_INPUT = DEFAULT_MEG_RESULT_DIR / "R2516_Morphosyntax_11.18.2026_Run1_NR-raw.fif"
DEFAULT_FIGURES_DIR = REPO_ROOT / "figures"

# Hierarchical MNE event_id mapping matching port_open_send.py (Stimulus 1 triggers)
S1_EVENT_ID = {
    "Comp/Phrase/Space": 15,
    "Comp/Phrase/Nospace": 13,
    "Comp/Compound/Space": 14,
    "Comp/Compound/Nospace": 12,
    "List/Phrase/Space": 11,
    "List/Phrase/Nospace": 9,
    "List/Compound/Space": 10,
    "List/Compound/Nospace": 8,
    "SSELoc/Phrase": 5,
    "SSELoc/List": 6,
    "Lex/Word": 32,
    "Lex/Pseudoword": 64,
    "Lex/ConsonantString": 16,
}

DEFAULT_BADS = ["MEG 079"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run NELLAB MEG preprocessing pipeline and generate ERF plots."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help=f"Path to input *-raw.fif file (default: {DEFAULT_INPUT})",
    )
    parser.add_argument(
        "--l-freq",
        type=float,
        default=1.0,
        help="High-pass cutoff frequency in Hz (default: 1.0)",
    )
    parser.add_argument(
        "--h-freq",
        type=float,
        default=40.0,
        help="Low-pass cutoff frequency in Hz (default: 40.0)",
    )
    parser.add_argument(
        "--bads",
        nargs="*",
        default=DEFAULT_BADS,
        help=f"Bad channel names to mark before ICA (default: {DEFAULT_BADS})",
    )
    parser.add_argument(
        "--plot-raw",
        action="store_true",
        help="Open interactive raw MEG browser (highpass=0.5 Hz) before filtering.",
    )
    parser.add_argument(
        "--ica-exclude",
        type=int,
        nargs="*",
        default=None,
        help="ICA component indices to exclude (e.g., --ica-exclude 0 2).",
    )
    parser.add_argument(
        "--interactive-ica",
        action="store_true",
        help="Open ICA component/source browsers to select components interactively.",
    )
    parser.add_argument(
        "--refit-ica",
        action="store_true",
        help="Force refitting ICA even if a cached *-ica.fif file exists.",
    )
    parser.add_argument(
        "--run-pca",
        action="store_true",
        help="Run the optional 50-component PCA spatial filter check on cleaned data.",
    )
    parser.add_argument(
        "--reject-mag",
        type=float,
        default=3e-12,
        help="Peak-to-peak magnetometer rejection threshold in Tesla (default: 3e-12).",
    )
    parser.add_argument(
        "--tmin",
        type=float,
        default=-0.2,
        help="Epoch start time in seconds (default: -0.2).",
    )
    parser.add_argument(
        "--tmax",
        type=float,
        default=0.8,
        help="Epoch end time in seconds (default: 0.8).",
    )
    parser.add_argument(
        "--equalize-counts",
        action="store_true",
        help="Equalize trial counts across all 13 conditions after bad-epoch rejection.",
    )
    parser.add_argument(
        "--save-clean-raw",
        action="store_true",
        help="Save filtered + ICA + interpolated raw file as *_clean-raw.fif.",
    )
    parser.add_argument(
        "--stop-after",
        choices=["filter", "ica", "epochs", "plots"],
        default="plots",
        help="Stop pipeline after a specific stage (default: plots).",
    )
    parser.add_argument(
        "--no-show",
        action="store_true",
        help="Save PNG figures without opening interactive plot windows.",
    )
    return parser.parse_args()


def resolve_input_path(explicit_path: Path | None) -> Path:
    """Resolve the input raw .fif path from CLI args or meg_result/."""
    if explicit_path is not None:
        if not explicit_path.exists():
            raise FileNotFoundError(f"Input .fif file not found: {explicit_path}")
        return explicit_path

    if DEFAULT_INPUT.exists():
        return DEFAULT_INPUT

    candidates = sorted(
        p for p in DEFAULT_MEG_RESULT_DIR.glob("*-raw.fif")
        if not p.name.endswith("_clean-raw.fif")
    )
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        names = ", ".join(p.name for p in candidates)
        raise FileNotFoundError(
            f"Multiple *-raw.fif files in {DEFAULT_MEG_RESULT_DIR} ({names}); pass --input."
        )
    raise FileNotFoundError(
        f"No *-raw.fif file found at {DEFAULT_INPUT} or in {DEFAULT_MEG_RESULT_DIR}"
    )


def stem_base(input_path: Path) -> str:
    """Strip standard -raw / _raw suffix from filename stem."""
    stem = input_path.stem
    for suffix in ("-raw", "_raw"):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem


def load_raw(
    input_path: Path,
    bads: list[str],
    plot_raw: bool = False,
) -> mne.io.Raw:
    """Stage 1: Load continuous MEG data and mark bad channels before ICA."""
    print(f"\n[1/6] Loading raw data: {input_path}")
    raw = mne.io.read_raw_fif(input_path, preload=True)

    n_meg = len(mne.pick_types(raw.info, meg=True, exclude=[]))
    print(
        f"Loaded {n_meg} MEG channels | sfreq={raw.info['sfreq']} Hz | "
        f"duration={raw.times[-1]:.1f} s"
    )

    valid_bads = [ch for ch in bads if ch in raw.ch_names]
    if valid_bads:
        raw.info["bads"] = valid_bads
        print(f"Marked bad channels (prior to ICA): {raw.info['bads']}")

    if plot_raw:
        raw.plot(
            picks="meg",
            duration=60,
            n_channels=min(157, n_meg),
            highpass=0.5,
            filtorder=4,
            block=True,
        )

    return raw


def run_temporal_filtering(
    raw: mne.io.Raw,
    l_freq: float,
    h_freq: float,
    psd_out: Path,
    show: bool = False,
) -> mne.io.Raw:
    """Stage 2: Apply FIR bandpass filtering and save filtered MEG PSD plot."""
    print(f"\n[2/6] Temporal filtering: {l_freq}-{h_freq} Hz FIR bandpass...")
    raw_filt = raw.copy().filter(l_freq=l_freq, h_freq=h_freq)

    psd = raw_filt.compute_psd(picks="meg", fmax=h_freq)
    fig = psd.plot(show=show)
    psd_out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(psd_out, dpi=150, bbox_inches="tight")
    if not show:
        plt.close(fig)
    print(f"Saved filtered PSD plot: {psd_out}")
    return raw_filt


def run_ica(
    raw_filt: mne.io.Raw,
    ica_path: Path,
    figures_dir: Path,
    base: str,
    exclude: list[int] | None = None,
    interactive: bool = False,
    refit: bool = False,
    show: bool = False,
) -> tuple[mne.io.Raw, mne.preprocessing.ICA]:
    """Stage 3: Fit/load FastICA, save component figures, and apply ICA cleaning."""
    print("\n[3/6] ICA (FastICA, n_components=0.95)...")
    if ica_path.exists() and not refit:
        print(f"Loading cached ICA from: {ica_path}")
        ica = mne.preprocessing.read_ica(ica_path)
    else:
        ica = mne.preprocessing.ICA(
            n_components=0.95,
            method="fastica",
            random_state=1119,
        )
        ica.fit(raw_filt, reject={"mag": 5e-12}, reject_by_annotation=True)
        ica_path.parent.mkdir(parents=True, exist_ok=True)
        ica.save(ica_path, overwrite=True)
        print(f"Fitted {ica.n_components_} ICA components and saved: {ica_path}")

    if exclude is not None:
        ica.exclude = list(exclude)

    figures_dir.mkdir(parents=True, exist_ok=True)
    comp_figs = ica.plot_components(show=False)
    if not isinstance(comp_figs, list):
        comp_figs = [comp_figs]
    for idx, fig in enumerate(comp_figs):
        suffix = f"_{idx + 1}" if len(comp_figs) > 1 else ""
        comp_out = figures_dir / f"{base}_ica_components{suffix}.png"
        fig.savefig(comp_out, dpi=150, bbox_inches="tight")
        if not show:
            plt.close(fig)
        print(f"Saved ICA component topographies: {comp_out}")

    # Save a 60s static source preview (starting at t=140s during task) using matplotlib
    sources = ica.get_sources(raw_filt)
    start_s = min(140.0, max(0.0, raw_filt.times[-1] - 60.0))
    stop_s = min(start_s + 60.0, raw_filt.times[-1])
    s_data, s_times = sources[:, sources.time_as_index(start_s)[0] : sources.time_as_index(stop_s)[0]]
    n_comp = s_data.shape[0]
    fig_src, ax = plt.subplots(figsize=(14, max(6, 0.35 * n_comp)))
    spacing = 6.0 * np.median(np.std(s_data, axis=1))
    for i in range(n_comp):
        color = "crimson" if i in ica.exclude else "steelblue"
        ax.plot(s_times, s_data[i] - i * spacing, color=color, linewidth=0.6)
    ax.set_yticks([-i * spacing for i in range(n_comp)])
    ax.set_yticklabels([f"ICA{i:03d}" + (" *" if i in ica.exclude else "") for i in range(n_comp)])
    ax.set_xlabel("Time (s)")
    ax.set_title(f"ICA Component Time Series ({start_s:.0f}-{stop_s:.0f} s)")
    src_out = figures_dir / f"{base}_ica_sources.png"
    fig_src.savefig(src_out, dpi=150, bbox_inches="tight")
    if not show:
        plt.close(fig_src)
    print(f"Saved ICA source time series: {src_out}")

    if interactive:
        ica.plot_sources(raw_filt, start=start_s, stop=stop_s, block=True)
        ica.plot_components(inst=raw_filt)
        plt.show()
        print(f"Interactively selected ica.exclude: {ica.exclude}")
        ica.save(ica_path, overwrite=True)

    if ica.exclude:
        print(f"Applying ICA, excluding components: {ica.exclude}")
        raw_clean = ica.apply(raw_filt.copy())
    else:
        print("No ICA components excluded (pass --ica-exclude or --interactive-ica to remove artifacts).")
        raw_clean = raw_filt.copy()

    return raw_clean, ica


def run_spatial_filtering(
    raw_clean: mne.io.Raw,
    run_pca: bool = False,
) -> mne.io.Raw:
    """Stage 4: Interpolate bad channels after ICA, and optionally verify PCA."""
    print("\n[4/6] Spatial filtering (bad channel interpolation)...")
    if raw_clean.info["bads"]:
        print(f"Interpolating bad channels: {raw_clean.info['bads']}")
        raw_interp = raw_clean.copy().interpolate_bads(reset_bads=True)
        print(f"Remaining bads after reset_bads=True: {raw_interp.info['bads']}")
    else:
        print("No bad channels to interpolate.")
        raw_interp = raw_clean

    if run_pca:
        from mne.decoding import UnsupervisedSpatialFilter
        from sklearn.decomposition import PCA

        print("Running optional 50-component PCA spatial filter check...")
        meg_data = raw_interp.get_data(picks="meg")
        pca = PCA(n_components=50)
        usf = UnsupervisedSpatialFilter(pca, average=False)
        # UnsupervisedSpatialFilter expects (n_epochs, n_channels, n_times)
        _ = usf.fit_transform(meg_data[np.newaxis, :, :])
        fitted_pca = getattr(usf, "estimator_", pca)
        var_exp = float(np.sum(fitted_pca.explained_variance_ratio_) * 100.0)
        print(f"PCA (50 components) variance explained: {var_exp:.2f}%")

    return raw_interp


def extract_s1_events(raw: mne.io.Raw) -> np.ndarray:
    """
    Decode Stimulus 1 events from MISC 001-007 trigger channels (ch160-ch166).

    In kit2fiff, STI 014 may have inverted trough polarity (resting at 255),
    while MISC 001-007 preserve clean 0 V -> 5 V trigger pulses per line.
    Stimulus 1 and Stimulus 2 alternate ~0.817 s apart; trials are >= 1.5 s apart.
    """
    misc_chs = [f"MISC 00{i}" for i in range(1, 8)]
    if all(ch in raw.ch_names for ch in misc_chs):
        data = raw.get_data(picks=misc_chs)
        bits = (data > 2.5).astype(int)
        code = np.zeros(bits.shape[1], dtype=int)
        for bit_idx in range(7):
            code |= bits[bit_idx] << bit_idx

        onsets = np.where((code[1:] > 0) & (code[:-1] == 0))[0] + 1
        # Sample max across a 5-sample window to avoid 1-sample edge skew across lines
        codes = np.array([int(np.max(code[idx : idx + 5])) for idx in onsets])

        # Identify Stimulus 1 events: first event or preceded by >= 1.2 s gap
        s1_mask = np.zeros(len(onsets), dtype=bool)
        if len(onsets) > 0:
            s1_mask[0] = True
            dts = np.diff(onsets) / raw.info["sfreq"]
            s1_mask[1:] = dts >= 1.2

        s1_samples = onsets[s1_mask] + raw.first_samp
        s1_codes = codes[s1_mask]
        events = np.column_stack(
            [s1_samples, np.zeros(len(s1_samples), dtype=int), s1_codes]
        )
        print(
            f"Decoded {len(onsets)} total triggers from MISC 001-007 -> "
            f"{len(events)} Stimulus 1 events."
        )
        return events

    events = mne.find_events(raw, min_duration=0.002)
    print(f"Found {len(events)} events from STI channel.")
    return events


def run_epoching(
    raw_interp: mne.io.Raw,
    epochs_path: Path,
    tmin: float = -0.2,
    tmax: float = 0.8,
    reject_mag: float = 3e-12,
    equalize_counts: bool = False,
) -> mne.Epochs:
    """Stage 5: Extract Stimulus 1 epochs, baseline-correct, and reject noisy epochs."""
    print(f"\n[5/6] Epoching (tmin={tmin}, tmax={tmax}, baseline=({tmin}, 0.0))...")
    events = extract_s1_events(raw_interp)
    picks_meg = mne.pick_types(raw_interp.info, meg=True, eeg=False, eog=False, stim=False)

    epochs = mne.Epochs(
        raw_interp,
        events,
        event_id=S1_EVENT_ID,
        tmin=tmin,
        tmax=tmax,
        baseline=(tmin, 0.0),
        picks=picks_meg,
        reject={"mag": reject_mag},
        preload=True,
    )

    print(f"Retained {len(epochs)} / {len(events)} epochs after reject={{'mag': {reject_mag:.1e}}}.")
    for cond in S1_EVENT_ID:
        print(f"  {cond:25s}: {len(epochs[cond]):2d} epochs")

    if equalize_counts:
        epochs, _ = epochs.equalize_event_counts(event_ids=list(S1_EVENT_ID.keys()))
        print(f"Equalized counts -> {len(epochs)} total epochs ({len(epochs) // 13} per condition).")

    epochs_path.parent.mkdir(parents=True, exist_ok=True)
    epochs.save(epochs_path, overwrite=True)
    print(f"Saved cleaned epochs: {epochs_path}")
    return epochs


def gfp_rms(evoked: mne.Evoked) -> np.ndarray:
    """Compute root-mean-square (GFP) across MEG channels in fT."""
    return np.sqrt(np.mean(evoked.data ** 2, axis=0)) * 1e15


def generate_erf_plots(
    epochs: mne.Epochs,
    figures_dir: Path,
    base: str,
    show: bool = False,
) -> None:
    """Stage 6: Generate grand-average, factorial, 8-condition, and localizer ERF plots."""
    print("\n[6/6] Generating ERF plots...")
    figures_dir.mkdir(parents=True, exist_ok=True)

    # 1. Grand-average evoked plot_joint (butterfly + topomaps)
    evoked_all = epochs.average()
    fig_joint = evoked_all.plot_joint(
        title=f"{base} — Grand-Average Stimulus 1 ERF (n={len(epochs)})",
        show=show,
    )
    joint_out = figures_dir / f"{base}_erf_grand_average_joint.png"
    fig_joint.savefig(joint_out, dpi=150, bbox_inches="tight")
    if not show:
        plt.close(fig_joint)
    print(f"Saved: {joint_out}")

    # 2. 2x2x2 Critical Factor comparisons (GFP/RMS across all MEG sensors)
    times_ms = epochs.times * 1e3
    factor_pairs = [
        ("Composition: Comp vs List", ("Comp", "tab:blue"), ("List", "tab:orange")),
        ("Structure: Phrase vs Compound", ("Phrase", "tab:green"), ("Compound", "tab:red")),
        ("Spacing: Space vs Nospace", ("Space", "tab:purple"), ("Nospace", "tab:brown")),
    ]
    fig_fac, axes = plt.subplots(1, 3, figsize=(15, 4.2), sharey=True)
    for ax, (title, (k1, c1), (k2, c2)) in zip(axes, factor_pairs):
        ev1 = epochs[k1].average()
        ev2 = epochs[k2].average()
        ax.plot(times_ms, gfp_rms(ev1), label=f"{k1} (n={len(epochs[k1])})", color=c1, lw=2.0)
        ax.plot(times_ms, gfp_rms(ev2), label=f"{k2} (n={len(epochs[k2])})", color=c2, lw=2.0)
        ax.axvline(0, color="k", ls="--", lw=0.9)
        ax.axvspan(0, 300, color="0.9", alpha=0.45)
        ax.set_title(title)
        ax.set_xlabel("Time (ms)")
        ax.legend(frameon=False, fontsize=9)
        ax.grid(alpha=0.25)
    axes[0].set_ylabel("Global Field Power (RMS, fT)")
    fig_fac.suptitle(f"{base} — Critical 2x2x2 Main Effects (MEG GFP)", y=1.03)
    fig_fac.tight_layout()
    fac_out = figures_dir / f"{base}_erf_critical_factors.png"
    fig_fac.savefig(fac_out, dpi=150, bbox_inches="tight")
    if not show:
        plt.close(fig_fac)
    print(f"Saved: {fac_out}")

    # 3. All 8 Critical Conditions GFP
    crit_keys = [k for k in S1_EVENT_ID if k.startswith(("Comp/", "List/"))]
    fig_crit, ax_crit = plt.subplots(figsize=(10, 5))
    cmap = plt.get_cmap("tab10")
    for idx, key in enumerate(crit_keys):
        ev = epochs[key].average()
        ls = "-" if key.startswith("Comp/") else "--"
        ax_crit.plot(
            times_ms,
            gfp_rms(ev),
            label=f"{key} (n={len(epochs[key])})",
            color=cmap(idx % 10),
            ls=ls,
            lw=1.8,
        )
    ax_crit.axvline(0, color="k", ls="--", lw=0.9)
    ax_crit.axvspan(0, 300, color="0.9", alpha=0.4)
    ax_crit.set_title(f"{base} — All 8 Critical Conditions (MEG GFP)")
    ax_crit.set_xlabel("Time (ms)")
    ax_crit.set_ylabel("Global Field Power (RMS, fT)")
    ax_crit.legend(ncol=2, frameon=False, fontsize=8.5)
    ax_crit.grid(alpha=0.25)
    fig_crit.tight_layout()
    crit_out = figures_dir / f"{base}_erf_critical_8conditions.png"
    fig_crit.savefig(crit_out, dpi=150, bbox_inches="tight")
    if not show:
        plt.close(fig_crit)
    print(f"Saved: {crit_out}")

    # 4. Localizer conditions (SSELocalizer & Lexicality)
    fig_loc, (ax_sse, ax_lex) = plt.subplots(1, 2, figsize=(11.5, 4.2), sharey=True)
    for key, col in [("SSELoc/Phrase", "tab:blue"), ("SSELoc/List", "tab:orange")]:
        ev = epochs[key].average()
        ax_sse.plot(times_ms, gfp_rms(ev), label=f"{key} (n={len(epochs[key])})", color=col, lw=2.0)
    ax_sse.axvline(0, color="k", ls="--", lw=0.9)
    ax_sse.axvspan(0, 300, color="0.9", alpha=0.4)
    ax_sse.set_title("SSELocalizer: Phrase vs List")
    ax_sse.set_xlabel("Time (ms)")
    ax_sse.set_ylabel("Global Field Power (RMS, fT)")
    ax_sse.legend(frameon=False, fontsize=9)
    ax_sse.grid(alpha=0.25)

    for key, col in [
        ("Lex/Word", "tab:green"),
        ("Lex/Pseudoword", "tab:purple"),
        ("Lex/ConsonantString", "tab:red"),
    ]:
        ev = epochs[key].average()
        ax_lex.plot(times_ms, gfp_rms(ev), label=f"{key} (n={len(epochs[key])})", color=col, lw=2.0)
    ax_lex.axvline(0, color="k", ls="--", lw=0.9)
    ax_lex.axvspan(0, 300, color="0.9", alpha=0.4)
    ax_lex.set_title("Lexicality Localizer")
    ax_lex.set_xlabel("Time (ms)")
    ax_lex.legend(frameon=False, fontsize=9)
    ax_lex.grid(alpha=0.25)

    fig_loc.suptitle(f"{base} — Localizer Conditions (MEG GFP)", y=1.03)
    fig_loc.tight_layout()
    loc_out = figures_dir / f"{base}_erf_localizers.png"
    fig_loc.savefig(loc_out, dpi=150, bbox_inches="tight")
    if not show:
        plt.close(fig_loc)
    print(f"Saved: {loc_out}")


def main() -> None:
    args = parse_args()
    input_path = resolve_input_path(args.input)
    base = stem_base(input_path)
    out_dir = input_path.parent

    raw = load_raw(
        input_path,
        bads=args.bads,
        plot_raw=args.plot_raw and not args.no_show,
    )

    psd_out = DEFAULT_FIGURES_DIR / f"{base}_psd_{args.l_freq:g}-{args.h_freq:g}Hz.png"
    raw_filt = run_temporal_filtering(
        raw,
        l_freq=args.l_freq,
        h_freq=args.h_freq,
        psd_out=psd_out,
        show=not args.no_show,
    )
    if args.stop_after == "filter":
        return

    ica_path = out_dir / f"{base}-ica.fif"
    raw_clean, _ = run_ica(
        raw_filt,
        ica_path=ica_path,
        figures_dir=DEFAULT_FIGURES_DIR,
        base=base,
        exclude=args.ica_exclude,
        interactive=args.interactive_ica and not args.no_show,
        refit=args.refit_ica,
        show=not args.no_show,
    )
    if args.stop_after == "ica":
        return

    raw_interp = run_spatial_filtering(raw_clean, run_pca=args.run_pca)
    if args.save_clean_raw:
        clean_raw_path = out_dir / f"{base}_clean-raw.fif"
        raw_interp.save(clean_raw_path, overwrite=True)
        print(f"Saved cleaned raw data: {clean_raw_path}")

    epochs_path = out_dir / f"{base}-epo.fif"
    epochs = run_epoching(
        raw_interp,
        epochs_path=epochs_path,
        tmin=args.tmin,
        tmax=args.tmax,
        reject_mag=args.reject_mag,
        equalize_counts=args.equalize_counts,
    )
    if args.stop_after == "epochs":
        return

    generate_erf_plots(
        epochs,
        figures_dir=DEFAULT_FIGURES_DIR,
        base=base,
        show=not args.no_show,
    )

    if not args.no_show:
        plt.show()


if __name__ == "__main__":
    main()
