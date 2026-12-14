import math
import os
import shutil
import subprocess
from os import path
from pathlib import Path
from typing import Literal

import click
import mrcfile
import pandas as pd
import starfile

from tomotools.utils import mdocfile, tomogram
from tomotools.utils.tiltseries import (
    TiltSeries,
    align_with_areTomo,
    align_with_imod,
    aretomo_executable,
    bin_tiltseries,
    dose_filter,
    parse_ctfplotter,
    parse_darkimgs,
    run_ctfplotter,
    write_ctfplotter,
)


def aretomo_export(ts: TiltSeries):
    """Export AreTomo alignments to xf using -OutImod 2."""
    mdoc = mdocfile.read(ts.mdoc)

    angpix = ts.angpix

    with mrcfile.mmap(ts.path) as mrc:
        labels = mrc.get_labels()

    aln_file = ts.path.with_suffix(".aln")

    ali_stack = ts.path.with_name(f"{ts.path.stem}_ali.mrc")

    # Output paths for AreTomo and AreTomo2 look different
    imod_dir_at = ts.path.parent / f"{ali_stack.stem}_Imod"
    imod_dir_at2 = ts.path.parent / f"{ts.path.stem}_Imod"

    if path.isdir(imod_dir_at):
        if (imod_dir_at / f"{ali_stack.stem}.st").is_file():
            ali_stack_imod = TiltSeries(imod_dir_at / f"{ali_stack.stem}.st")
        else:
            raise FileNotFoundError(f"No exported imod stack found in {imod_dir_at}")

    elif path.isdir(imod_dir_at2):
        if (imod_dir_at2 / f"{ts.path.stem}_st.mrc").is_file():
            ali_stack_imod = TiltSeries(imod_dir_at2 / f"{ts.path.stem}_st.mrc")
        else:
            raise FileNotFoundError(f"No exported imod stack found in {imod_dir_at2}")

    elif not path.isfile(aln_file):
        raise FileNotFoundError(
            f"{ts.path}: No previous alignment was found at {aln_file}."
        )

    else:
        aretomo_exe = aretomo_executable()
        if aretomo_exe is None:
            raise FileNotFoundError("AreTomo executable not found.")
        subprocess.run(
            [
                aretomo_exe,
                "-InMrc",
                ts.path,
                "-OutMrc",
                ali_stack,
                "-AlnFile",
                aln_file,
                "-TiltCor",
                "0",
                "-VolZ",
                "0",
                "-OutImod",
                "2",
            ],
            stdout=subprocess.DEVNULL,
            check=True,
        )

        if path.isdir(imod_dir_at):
            ali_stack_imod = TiltSeries(imod_dir_at / f"{ali_stack.stem}.st")
        elif path.isdir(imod_dir_at2):
            ali_stack_imod = TiltSeries(imod_dir_at2 / f"{ts.path.stem}_st.mrc")
        else:
            raise FileNotFoundError(f"No exported imod stack found in {ts.path.parent}")

        with mrcfile.mmap(ali_stack, mode="r+") as mrc:
            mrc.voxel_size = str(angpix)
            mrc.update_header_stats()

    with mrcfile.mmap(ali_stack_imod.path, mode="r+") as mrc:
        mrc.voxel_size = str(angpix)

        if len(mrc.get_labels()) == 0:
            for label in labels:
                mrc.add_label(label)
        mrc.update_header_stats()

    # Get view exclusion list and create appropriate mdoc
    exclude = parse_darkimgs(ts)

    mdoc_cleaned = mdoc

    mdoc_cleaned["sections"] = [
        ele for idx, ele in enumerate(mdoc["sections"]) if idx not in exclude
    ]

    mdocfile.write(mdoc_cleaned, ali_stack_imod.mdoc)

    return ali_stack_imod


def make_warp_dir(
    ts: TiltSeries,
    project_dir: Path,
    frames_strategy: (
        tuple[Literal["skip"], None]
        | tuple[Literal["extract"], None]
        | tuple[Literal["copy"], Path]
        | tuple[Literal["link"], Path]
    ),
    imod: bool = False,
    prefix: str = "",
):
    """Export tiltseries to Warp."""
    ts_path = ts.path
    mdoc_path = ts.mdoc
    xf_path = ts_path.with_suffix(".xf")
    ta_solution_path = ts.path.parent / "taSolution.log"
    tlt_file = ts_path.with_suffix(".tlt")
    rawtlt_file = ts_path.with_suffix(".rawtlt")
    required_files = [ts_path, mdoc_path, xf_path]

    ts_root = prefix + ts.path.stem

    if imod:
        required_files.append(ta_solution_path)

    # Check that all files are present
    for file in required_files:
        if not file.is_file():
            click.echo(f"Required file {file} not found for {ts.path.name}.", err=True)
            return
    if not (tlt_file.is_file() or rawtlt_file.is_file()):
        click.echo(
            f"Required tlt or rawtlt file not found for {ts.path.name}.", err=True
        )
        return
    # Create imod subdirectory
    # copy alignment files (to protect against later modification)
    ts_dir = project_dir / "imod" / ts_root
    ts_dir.mkdir()

    shutil.copy(xf_path, ts_dir / (ts_root + ".xf"))
    if imod:
        shutil.copy(ta_solution_path, ts_dir)
    if tlt_file.is_file():
        shutil.copy(tlt_file, ts_dir / (ts_root + ".tlt"))
    elif rawtlt_file.is_file():
        shutil.copy(rawtlt_file, ts_dir / (ts_root + ".rawtlt"))

    # invert tilt-angles in tlt file (done during import in Warp 1.X)
    invert_tlt_files(ts_dir)
    # copy frames to frames subfolder instead of main folder
    frame_target_dir = project_dir / "frames"

    # Read mdoc, fix date bug
    mdoc = mdocfile.read(ts.mdoc)
    mdoc = mdocfile.downgrade_DateTime(mdoc)

    frames_mode, frames_dir = frames_strategy
    match frames_mode:
        case "copy" | "link":
            assert frames_dir is not None
            try:
                written_files = _link_or_copy_frames(
                    mdoc, frames_dir, frame_target_dir, frames_mode, prefix,
                )
            except ValueError as e:
                click.echo(f"Error processing frames for {ts.path.name}: {e}", err=True)
                return
        case "extract":
            written_files = _extract_frames(ts, mdoc, frame_target_dir, prefix)
        case "skip":
            written_files = []
    if len(written_files) > 0 and len(mdoc["sections"]) != len(written_files):
        click.echo(
            f"Error: mismatch between mdoc entries and frames in {ts.path.name}",
            err=True,
        )
        return
    for subframe_path, section in zip(written_files, mdoc["sections"]):
        section["SubFramePath"] = "X:\\WarpDir\\" + subframe_path.name
    mdocfile.write(mdoc, project_dir / "mdoc" / f"{ts_root}.mdoc")


def _get_subframes(mdoc: dict, src_dir: Path) -> list[Path]:
    if not all("SubFramePath" in section for section in mdoc["sections"]):
        raise ValueError("No SubFramePath in mdoc")
    subframes: list[Path] = []
    for section in mdoc["sections"]:
        subframe_path = mdocfile.find_relative_path(
            Path(src_dir),
            Path(section.get("SubFramePath", "").replace("\\", path.sep)),
        )
        if subframe_path is None:
            raise ValueError(
                f"Could not find relative path for SubFramePath:"
                f"{section.get('SubFramePath')}"
            )
        subframes.append(subframe_path)
    return subframes


def _link_or_copy_frames(
    mdoc: dict, src_dir: Path, target_dir: Path, mode: Literal["link", "copy"], prefix: str="",
) -> list[Path]:
    # Check, whether all tlts have SubFrameImages
    subframes = _get_subframes(mdoc, src_dir)
    written_files: list[Path] = []
    for file in subframes:
        target = target_dir / (prefix + file.name)
        source = file if file.is_absolute() else Path.cwd() / file
        if mode == "link":
            os.symlink(os.path.relpath(source, start=target.parent), target)
        else:
            shutil.copy(source, target)
        written_files.append(target)
    return written_files


def _extract_frames(ts: TiltSeries, mdoc: dict, target_dir: Path, prefix: str="") -> list[Path]:
    subprocess.run(
        [
            "newstack",
            "-split",
            "0",
            "-append",
            "mrc",
            "-in",
            ts.path,
            target_dir / (prefix + ts.path.stem + "_sec_"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(target_dir.glob(ts.path.stem + "_sec_[0-9][0-9].mrc"))


def ctfplotter_aretomo_export(ts: TiltSeries):
    """Exclude AreTomo Excludeview from ctfplotter file."""
    exclude = parse_darkimgs(ts)

    # If required run ctfplotter or just return results of previous run.
    # Perform on original TiltSeries to avoid interpolation artefacts.
    ctffile = parse_ctfplotter(run_ctfplotter(ts, False))

    # ctfplotter is 1-indexed, excludeviews are 0-indexed
    ctffile_cleaned = ctffile[
        ~ctffile.view_start.isin([str(ele + 1) for ele in exclude])
    ]

    # Write to AreTomo export folder
    ctf_out = write_ctfplotter(
        ctffile_cleaned,  # pyright: ignore[reportArgumentType]
        ts.path.parent / f"{ts.path.stem}_ali_Imod" / f"{ts.path.stem}_ali.defocus",
    )

    return ctf_out


def tomotwin_prep(tomotwin_dir, ts_list, thickness, uid, bin_up=True):
    """Prepare list of TS for TomoTwin."""
    tomotwin_dir = Path(tomotwin_dir)
    tomo_dir = tomotwin_dir / "tomo"

    if not path.isdir(tomotwin_dir):
        os.mkdir(tomotwin_dir)

    if not path.isdir(tomo_dir):
        os.mkdir(tomo_dir)

    for ts in ts_list:
        # bin to about 10 Apix, prefer round binning to avoid artifacts
        if bin_up is True:
            binning = math.ceil(10 / ts.angpix / 2) * 2
        else:
            binning = math.floor(10 / ts.angpix / 2) * 2

        ts_ali = align_with_imod(ts, True, False, binning=binning)

        rec = tomogram.Tomogram.from_tiltseries(
            ts_ali,
            binned=binning,
            sirt=0,
            thickness=round(thickness),
            convert_to_byte=False,
        )

        unique_name = f"{uid}_{ts.path.parent.absolute().name}.mrc"

        os.symlink(rec.path.absolute(), tomo_dir / unique_name)


def invert_tlt_files(ts_dir: Path):
    """Invert tilt angles in tlt file for WarpTools."""
    for tlt in ts_dir.glob("*.tlt"):
        tlt_inverted = []

        with open(tlt) as file:
            data = file.readlines()

        for line in data:
            # Remove whitespace, produced by imod
            line = line.strip()

            if len(line) == 0:
                continue

            elif line.startswith("-"):
                tlt_inverted.append(line.removeprefix("-"))

            else:
                tlt_inverted.append("-" + line)

        with open(tlt, "w+") as file:
            for line in tlt_inverted:
                file.write(f"{line}\n")


def _mean_defocus_A(defocus_file: Path) -> int:
    """Return mean defocus in Angstrom from a ctfplotter .defocus file."""
    df = parse_ctfplotter(defocus_file)
    return int(df["df_1_nm"].astype(float).mean() * 10)


def _tilt_range(ts: TiltSeries) -> tuple[int, int]:
    """Return (min_tilt, max_tilt) in degrees from the .tlt file of ts."""
    tlt_file = ts.path.with_suffix(".tlt")
    tilts = [
        float(line.strip())
        for line in tlt_file.read_text().splitlines()
        if line.strip()
    ]
    return round(min(tilts)), round(max(tilts))


def isonet_prep(
    isonet_dir: Path,
    ts_list: list[TiltSeries],
    thickness: int,
    binning: int,
    prefix: str,
    aretomo: bool,
) -> None:
    """Align, dose-filter and reconstruct EVN/ODD halves; write IsoNet2 STAR file.

    Expects all tilt series in ts_list to already have EVN/ODD halves and a
    ctfplotter defocus file (run_ctfplotter should have been called beforehand).

    For each tilt series:
      1. Align: imod (previous=True) or AreTomo (fresh).
      2. Dose-filter full stack and EVN/ODD halves.
      3. Reconstruct EVN/ODD tomograms with plain WBP (no CTF correction).
      4. Symlink EVN/ODD halves into <isonet_dir>/tomo/.

    Writes isonet2_tomos_bin_<binning>.star in isonet_dir.
    """
    tomo_dir = isonet_dir / "tomo"
    tomo_dir.mkdir(parents=True, exist_ok=True)

    starfile_name = isonet_dir / f"isonet2_tomos_bin_{binning}.star"

    if starfile_name.exists():
        prev_star = starfile.read(starfile_name)
    else:
        prev_star = pd.DataFrame()

    records = []
    for ts in ts_list:
        click.echo(f"Processing {ts.path.parent.name}...")

        # Align
        if aretomo:
            tiltseries_at = align_with_areTomo(
                ts,
                local=False,
                previous=False,
                do_evn_odd=True,
                gpu=None,
            )

            ts_ali = bin_tiltseries(
                tiltseries_at,
                bin=binning,
                do_evn_odd=True,
                overwrite=True,
            )

        else:
            ts_ali = align_with_imod(
                ts, binning=binning, previous=True, do_evn_odd=True
            )

        # Dose filter
        ts_filtered = dose_filter(ts_ali, do_evn_odd=True)

        # Reconstruct without CTF correction (plain WBP)
        tomo = tomogram.Tomogram.from_tiltseries(
            ts_filtered,
            binned=binning,
            sirt=0,
            thickness=thickness,
            convert_to_byte=False,
            do_EVN_ODD=True,
        )

        assert tomo.is_split and tomo.evn_path is not None and tomo.odd_path is not None

        # Symlink halves into output directory
        name = ts.path.parent.name
        out_name = f"{prefix}_{name}" if prefix else name
        evn_link = tomo_dir / f"{out_name}_even.mrc"
        odd_link = tomo_dir / f"{out_name}_odd.mrc"
        os.symlink(tomo.evn_path.absolute(), evn_link)
        os.symlink(tomo.odd_path.absolute(), odd_link)

        # Gather per-tomogram metadata for STAR file
        defocus_file = ts.defocus_file()
        defocus_A = _mean_defocus_A(defocus_file) if defocus_file else 0
        tilt_min, tilt_max = _tilt_range(ts)

        records.append(
            {
                "rlnTomoName": out_name,
                "rlnTomoReconstructedTomogramHalf1": str(Path("tomo") / evn_link.name),
                "rlnTomoReconstructedTomogramHalf2": str(Path("tomo") / odd_link.name),
                "rlnPixelSize": ts.angpix * binning,
                "rlnDefocus": defocus_A,
                "rlnTiltMin": tilt_min,
                "rlnTiltMax": tilt_max,
            }
        )

    output_star = pd.DataFrame.from_records(records)
    output_star["rlnVoltage"] = 300
    output_star["rlnSphericalAberration"] = 2.7
    output_star["rlnAmplitudeContrast"] = 0.07
    output_star["rlnDeconvTomoName"] = "None"
    output_star["rlnMaskBoundary"] = "None"
    output_star["rlnMaskName"] = "None"
    output_star["rlnBoxFile"] = "None"
    output_star["rlnCorrectedTomoName"] = "None"
    output_star["rlnDenoisedTomoName"] = "None"
    output_star["rlnNumberSubtomo"] = round(6000 / len(output_star))

    full_star = pd.concat([prev_star, output_star], ignore_index=True)
    full_star["rlnIndex"] = full_star.index + 1
    full_star["rlnNumberSubtomo"] = round(6000 / len(output_star))

    starfile.write(full_star, isonet_dir / f"isonet2_tomos_bin_{binning}.star")
