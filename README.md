# tomotools

Scripts to make cryo-electron tomography a bit easier

## Usage

**Full options can be listed via:**

```
tomotools --help
tomotools [subcommand] --help
```

## Currently supported subcommands:

### Preprocessing & Reconstruction:

- **blend-montages**: Blends SerialEM montages, write results to separate folder.
  - Example: `tomotools blend-montages MMM*.mrc montages-blended`
- **preprocess**: Prepare tiltseries for reconstruction.
  - Takes data directory from SerialEM or Tomo5 as input and writes the final stacks to the target directory.
  - Frames are aligned using MotionCor2 and reordered if desired. Supports GainRef conversion from dm4 to mrc and the SerialEM-generated defects.txt.
  - Example: `tomotools preprocess --mcbin 1 --gainref frames/GainRef.dm4 *.mrc ts-aligned`
- **reconstruct**: Perform batch reconstruction using AreTomo or imod.
  - Takes tiltseries and their associated mdoc files as input, automatically identified associated EVN/ODD stacks. Finds alignment using AreTomo, then applies it to EVN/ODD stacks. Alternatively, can move files and then open `etomo`. Reconstruction is done using imod's `tilt`.
  - Example: `tomotools reconstruct --move --bin 4 --sirt 12 --do-evn-odd *.mrc`

### Denoising & Deconvolution

- **deconv**: Python implementation of Dimitry Tegunov's _tom_deconv.m_ script.

### Subtomogram Averaging Preparation

- **imod2warp**: Takes a list of tomogram folder with alignments or a file listing them and prepares everything for Warp or WarpTools.
- **warp2imod**: Takes a WarpTools project and a folder of imod-aligned tomogram folders and writes the alignments (and tilt angles) stored in Warp's xml files back to the imod `.xf`/`.tlt` files. Existing files are kept as `.xfbackup`/`.tltbackup`. The reverse of `ts_import_alignments`.
- **imod2tomotwin**: Takes a list of tomogram directories and reconstructs for TomoTwin picking.
- **fit-ctf**: Run imod ctfplotter on a set of tiltseries and save results to their folder.
- **reconstruct-3dctf**: Perform reconstruction using imods `ctf3d` function.
- **imod2isonet**: Takes a list of tilt series folders (imod- or AreTomo-aligned) with EVN/ODD half-stacks and reconstructs even/odd tomograms for IsoNet2, without CTF correction.
- **warp2isonet**: Reconstruct WarpTools-style tomograms for IsoNet2, skipping CTF correction (installation see below!).

### Other

- **semnavigator**: Display SerialEM navigator files to find back you tomogram positions.
- **create-movie**: Create a movie from a series of image files.
- **fix-header-angle**: Fix TiltAxisAngle in mrc header, can be useful after acquiring in Tomo5.
- **restore-frames**: Restore SubFramePath to mdoc of tiltseries preprocessed with tomotools < 0.4.
- **update**: Automatically pulls the most recent version from GitHub and runs `pip install --upgrade` on it.

## Dependencies

`tomotools` depends on commands from MotionCor2 or MotionCor3, IMOD, and AreTomo 1.X or AreTomo2 for full functionality. IMOD should be in PATH.
MotionCor2/3 and AreTomo2/3 can either be in PATH as `MotionCor2` / `MotionCor3` or `AreTomo` / `AreTomo2` respectively, or set using the envar `MOTIONCOR_EXECUTABLE` or `ARETOMO_EXECUTABLE`.

For `tomotools warp2isonet`, `torch-projectors` and `warpylib` are required, and need to be installed by the user.

## Installation

`tomotools` requires Python >= 3.12.
We suggest installing tomotools into its own conda / mamba environment.
If you can only access your userspace, consider using [micromamba](https://mamba.readthedocs.io/en/latest/user_guide/micromamba.html).

```
conda create -n tomotools python=3.12
conda activate tomotools
pip install git+https://github.com/tomotools/tomotools.git
```

With tomotools installed into a conda environment, you can then start tomotools with:

```
conda activate tomotools
tomotools --help
```

For `tomotools warp2isonet`, please install `warpylib` and `torch-projectors` manually, see [note on GPU compabibility](https://github.com/warpem/torch-projectors/blob/main/README.md) in `torch-projectors` README.

### Feedback, Bug Reports and Contributions are always welcome!
