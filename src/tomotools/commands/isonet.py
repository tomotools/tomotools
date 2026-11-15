import multiprocessing
import multiprocessing.synchronize
import warnings
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from typing import Self

import click
import mrcfile
import pandas as pd
import starfile

WARPYLIB_AVAILABLE = (
    find_spec("torch_projectors") is not None
    and find_spec("warpylib") is not None
    and find_spec("torch") is not None
)

warnings.filterwarnings(
    "ignore",
    message="To copy construct from a tensor",
    category=UserWarning,
)


@dataclass
class WarpSettings:
    path: Path
    processing_path: Path
    binning: float
    unbin_angpix: float
    dimensions_px: tuple[int, int, int]

    @classmethod
    def read(cls, path: Path) -> "Self":
        root = ET.parse(path).getroot()
        processing_folder = root.find("./Import/Param[@Name='ProcessingFolder']").get(
            "Value"
        )
        binning = float(root.find("./Import/Param[@Name='BinTimes']").get("Value"))
        unbin_angpix = float(
            root.find("./Import/Param[@Name='PixelSize']").get("Value")
        )
        dims = tuple(
            int(root.find(f"./Tomo/Param[@Name='Dimensions{axis}']").get("Value"))
            for axis in ("X", "Y", "Z")
        )
        return cls(
            path=path,
            processing_path=(Path(path).parent / processing_folder).resolve(),
            binning=binning,
            unbin_angpix=unbin_angpix,
            dimensions_px=dims,  # pyright: ignore[reportArgumentType]
        )

    def bin_angpix(self) -> float:
        return self.unbin_angpix * (2**self.binning)

    def dimension_angstrom(self) -> tuple[float, float, float]:
        return tuple(dim * self.unbin_angpix for dim in self.dimensions_px)  # pyright: ignore[reportReturnType]


_read_semaphore: multiprocessing.synchronize.Semaphore
_reconstruct_semaphore: multiprocessing.synchronize.Semaphore
_write_semaphore: multiprocessing.synchronize.Semaphore


def _init_worker(
    read_semaphore: "multiprocessing.synchronize.Semaphore",
    reconstruct_semaphore: "multiprocessing.synchronize.Semaphore",
    write_semaphore: "multiprocessing.synchronize.Semaphore",
):
    """Share semaphores limiting concurrent read/reconstruct/write calls with pool workers."""
    global _read_semaphore, _reconstruct_semaphore, _write_semaphore
    _read_semaphore = read_semaphore
    _reconstruct_semaphore = reconstruct_semaphore
    _write_semaphore = write_semaphore


@click.command()
@click.option(
    "--settings",
    "settings_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="Path to a warp_tiltseries.settings file (supplies the processing folder and tomogram dimensions).",
)
@click.option(
    "--isonet-dir",
    type=click.Path(file_okay=False, path_type=Path),
    required=True,
    help="Output folder for IsoNet2 processing.",
)
@click.option(
    "-b",
    "--bin",
    "binning",
    type=int,
    default=None,
    help="Binning level for reconstructions (relative to the Warp processing pixel size). Mutually exclusive with --angpix.",
)
@click.option(
    "--angpix",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    help="Explicit pixel size (A/px) for reconstructions. Mutually exclusive with --bin.",
)
@click.option(
    "--read-jobs",
    type=int,
    default=1,
    show_default=True,
    help="Number of concurrent image-loading (ts.load_images) operations.",
)
@click.option(
    "--reconstruct-jobs",
    type=int,
    default=1,
    show_default=True,
    help="Number of concurrent reconstruction (ts.reconstruct_full) operations.",
)
@click.option(
    "--write-jobs",
    type=int,
    default=1,
    show_default=True,
    help="Number of concurrent MRC-writing (mrcfile.write) operations.",
)
@click.option(
    "--reconstruct/--no-reconstruct",
    "reconstruct",
    default=True,
    show_default=True,
    help="Reconstruct even/odd tomograms. The star file is always written.",
)
@click.argument(
    "tomo_xmls",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    nargs=-1,
)
def warp2isonet(
    settings_path: Path,
    isonet_dir: Path,
    binning: int | None,
    angpix: float | None,
    read_jobs: int,
    reconstruct_jobs: int,
    write_jobs: int,
    reconstruct: bool,
    tomo_xmls: tuple[Path, ...] | list[Path],
):
    """Create tomograms.star file and reconstructions for IsoNet2."""
    if (binning is None) == (angpix is None):
        raise click.UsageError("Specify exactly one of --bin or --angpix.")

    settings = WarpSettings.read(settings_path)
    if angpix is not None:
        out_angpix = angpix
        star_suffix = f"{angpix:g}Apx"
    else:
        out_angpix = binning * settings.bin_angpix()
        star_suffix = f"bin_{binning}"
    tomo_dir = isonet_dir / "tomo"

    if not tomo_xmls:
        tomo_xmls = sorted(settings.processing_path.glob("*.xml"))
    tomo_xmls = filter_tomo_xmls(tomo_xmls)
    if len(tomo_xmls) == 0:
        click.echo("No tomograms found in processing folder.", err=True)
        return

    if reconstruct:
        (tomo_dir / "even").mkdir(parents=True, exist_ok=True)
        (tomo_dir / "odd").mkdir(parents=True, exist_ok=True)
        worker = partial(
            make_noCTF_EVNODD,
            out_angpix=out_angpix,
            tomo_dir=tomo_dir,
            warp_settings=settings,
        )

        mp_context = multiprocessing.get_context("spawn")
        read_semaphore = mp_context.Semaphore(read_jobs)
        reconstruct_semaphore = mp_context.Semaphore(reconstruct_jobs)
        write_semaphore = mp_context.Semaphore(write_jobs)

        with (
            mp_context.Pool(
                processes=read_jobs + reconstruct_jobs + write_jobs,
                initializer=_init_worker,
                initargs=(read_semaphore, reconstruct_semaphore, write_semaphore),
            ) as pool,
            click.progressbar(
                pool.imap_unordered(worker, tomo_xmls),
                length=len(tomo_xmls),
                label="Reconstructing...",
                show_pos=True,
            ) as bar,
        ):
            list(bar)

    output_star_list = [
        make_star_row(xml, out_angpix, tomo_dir, settings) for xml in tomo_xmls
    ]

    output_star = pd.DataFrame().from_records(output_star_list)

    output_star["rlnIndex"] = output_star.index + 1
    output_star["rlnVoltage"] = 300
    output_star["rlnSphericalAberration"] = 2.7
    output_star["rlnAmplitudeContrast"] = 0.07
    output_star["rlnDeconvTomoName"] = "None"
    output_star["rlnMaskBoundary"] = "None"
    output_star["rlnMaskName"] = "None"
    output_star["rlnBoxFile"] = "None"
    output_star["rlnCorrectedTomoName"] = "None"
    output_star["rlnDenoisedTomoName"] = "None"
    output_star["rlnNumberSubtomo"] = round(6000 / len(output_star.index))

    starfile.write(output_star, isonet_dir / f"isonet2_tomos_{star_suffix}.star")


def filter_tomo_xmls(xmls: Iterable[Path]):
    """Filter a list of xml files to only include tomogram xmls."""
    tomo_list: list[Path] = []
    for xml in xmls:
        if ET.parse(xml).getroot().tag == "TiltSeries":
            tomo_list.append(xml)
    return tomo_list


def half_map_paths(ts_path: Path, tomo_dir: Path) -> tuple[Path, Path]:
    """Return the (even, odd) output tomogram paths for a tilt series."""
    name = ts_path.with_suffix(".mrc").name
    return tomo_dir / "even" / name, tomo_dir / "odd" / name


def make_star_row(
    ts_path: Path,
    out_angpix: float,
    tomo_dir: Path,
    warp_settings: WarpSettings,
) -> dict:
    """Collect the IsoNet2 star-file values for one tilt series.

    Only reads metadata; does not reconstruct anything.

    Inputs:
        ts_path (Path): path to the TiltSeries xml file.
        out_angpix (float): pixel size of the reconstructions in Angstrom.
        tomo_dir (Path): folder containing the (expected) even/odd tomograms.
        warp_settings (WarpSettings): warp settings object.

    Returns:
        dict with all relevant values for one row of the IsoNet2 star file.
    """
    from warpylib import TiltSeries

    ts = TiltSeries(str(ts_path))
    y_offset = ts.level_angle_y
    evn_path, odd_path = half_map_paths(ts_path, tomo_dir)

    return {
        "rlnTomoName": ts_path.stem,
        "rlnTomoReconstructedTomogramHalf1": (
            tomo_dir.name / evn_path.relative_to(tomo_dir)
        ).as_posix(),
        "rlnTomoReconstructedTomogramHalf2": (
            tomo_dir.name / odd_path.relative_to(tomo_dir)
        ).as_posix(),
        "rlnPixelSize": out_angpix,
        "rlnDefocus": int(ts.ctf.get_copy().defocus * 10000),
        "rlnTiltMin": round(ts.min_tilt + y_offset),
        "rlnTiltMax": round(ts.max_tilt + y_offset),
    }


def make_noCTF_EVNODD(
    ts_path: Path,
    out_angpix: float,
    tomo_dir: Path,
    warp_settings: WarpSettings,
) -> tuple[Path, Path]:
    """Reconstruct EVN/ODD tomograms without any CTF modulation.

    Inputs:
        ts_path (Path): path to the TiltSeries file.
        out_angpix (float): pixel size to reconstruct at in Angstrom.
        tomo_dir (Path): output folder for tomograms.
        warp_settings (WarpSettings): warp settings object with processing folder and tomogram dimensions.

    Returns:
        (even_path, odd_path): paths of the written tomograms.
    """
    import torch
    from warpylib import TiltSeries

    ts = TiltSeries(str(ts_path))

    # set global CTF variables to disable CTF
    ts.ctf.amplitude = 1
    ts.ctf.cc = 0
    ts.ctf.cs = 0
    ts.ctf.defocus = 0
    ts.ctf.defocus_delta = 0

    ts.grid_ctf_defocus.values = torch.zeros(  # pyright: ignore[reportPossiblyUnboundVariable]
        ts.grid_ctf_defocus.flat_values.shape
    )
    ts.grid_ctf_defocus_delta.values = torch.zeros(  # pyright: ignore[reportPossiblyUnboundVariable]
        ts.grid_ctf_defocus_delta.flat_values.shape
    )

    # Tomogram dimensions in the xml file are missing the Z dimension
    # so it's calculated from the warp settings
    ts.volume_dimensions_physical = torch.tensor(warp_settings.dimension_angstrom())
    evn_path, odd_path = half_map_paths(ts_path, tomo_dir)

    with _read_semaphore:
        _, ts_evn, ts_odd = ts.load_images(
            original_pixel_size=warp_settings.bin_angpix(),
            desired_pixel_size=out_angpix,
            load_half_averages=True,
        )

    with _reconstruct_semaphore:
        tomo_evn = ts.reconstruct_full(
            tilt_data=ts_evn,
            pixel_size=out_angpix,
            volume_dimensions_physical=ts.volume_dimensions_physical,
        )
        tomo_odd = ts.reconstruct_full(
            tilt_data=ts_odd,
            pixel_size=out_angpix,
            volume_dimensions_physical=ts.volume_dimensions_physical,
        )

    with _write_semaphore:
        mrcfile.write(
            evn_path, data=tomo_evn.numpy(), overwrite=True, voxel_size=out_angpix
        )
        mrcfile.write(
            odd_path, data=tomo_odd.numpy(), overwrite=True, voxel_size=out_angpix
        )

    ts.save_meta(tomo_dir / ts_path.name)
    return evn_path, odd_path
