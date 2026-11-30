import argparse
import filecmp
import time
from pathlib import Path

import numpy as np
import xarray as xr
import zarr

from definitions import experiments, env, verify_mode
from archive import get_archive_dir
from expected_output import zarr_relpaths, checkpoint_filenames, stats_filename, run_log_filenames, post_log_filenames


def check_byte_identical(to_archive_chunk_dir, from_archive_chunk_dir, kinds, backend):
    expected = zarr_relpaths()
    mismatches = []

    for kind in kinds:
        t0 = time.time()
        n_files = 0

        for relpath in expected[kind]:
            to_archive_path = to_archive_chunk_dir / kind / relpath
            from_archive_path = from_archive_chunk_dir / kind / relpath

            for entry in backend.list_tree(to_archive_path):
                f1 = to_archive_path / entry.relpath
                f2 = from_archive_path / entry.relpath
                n_files += 1
                if not filecmp.cmp(f1, f2, shallow=False):
                    mismatches.append(str(f2))

        print(f'- Byte-compared {kind}: {n_files} files, elapsed = {time.time() - t0:.2f} s')

    return mismatches


def check_raw_files_byte_identical(work_dir, from_archive_chunk_dir, subdir, filenames, backend):
    t0 = time.time()
    mismatches = []

    for filename in filenames:
        f1 = work_dir / filename
        f2 = from_archive_chunk_dir / subdir / filename
        if not filecmp.cmp(f1, f2, shallow=False):
            mismatches.append(str(f2))

    print(f'- Byte-compared {subdir}: {len(filenames)} files, elapsed = {time.time() - t0:.2f} s')
    return mismatches


def check_archived_hashes(to_archive_chunk_dir, archive_chunk_dir, kinds, backend):
    expected = zarr_relpaths()
    mismatches = []

    for kind in kinds:
        t0 = time.time()

        for relpath in expected[kind]:
            to_archive_path = to_archive_chunk_dir / kind / relpath
            archive_path = archive_chunk_dir / kind / relpath

            mismatches += [f'{archive_path}/{p}' for p in backend.check_tree(to_archive_path, archive_path)]

        print(f'- Hash-checked {kind}: {len(expected[kind])} stores, elapsed = {time.time() - t0:.2f} s')

    return mismatches


def check_raw_files_archived_hashes(work_dir, archive_chunk_dir, subdir, filenames, backend):
    t0 = time.time()

    archive_dir = archive_chunk_dir / subdir
    mismatches = [f'{archive_dir}/{p}' for p in backend.check_files(work_dir, archive_dir, filenames)]

    print(f'- Hash-checked {subdir}: {len(filenames)} files, elapsed = {time.time() - t0:.2f} s')
    return mismatches


def store_has_missing_chunks(store_path):
    ds = xr.open_zarr(store_path, consolidated=False)
    var_name = next(iter(ds.data_vars))
    array = zarr.open_group(store=str(store_path), mode='r')[var_name]

    return array.nchunks_initialized != array.nchunks


def store_non_finite_count(store_path):
    ds = xr.open_zarr(store_path, consolidated=False)
    var_name = next(iter(ds.data_vars))
    data = ds[var_name].data

    return int((~np.isfinite(data)).sum().compute())


def check_no_missing_chunks(chunk_dir, kinds):
    expected = zarr_relpaths()
    stores_with_missing_chunks = []

    for kind in kinds:
        t0 = time.time()
        n_stores = 0

        for relpath in expected[kind]:
            store_path = chunk_dir / kind / relpath
            n_stores += 1

            if store_has_missing_chunks(store_path):
                stores_with_missing_chunks.append(str(store_path))

        print(f'- Checked for missing chunks in {kind}: {n_stores} stores, elapsed = {time.time() - t0:.2f} s')

    return stores_with_missing_chunks


def check_decode_finite(chunk_dir, kinds):
    expected = zarr_relpaths()
    stores_with_non_finite = []

    for kind in kinds:
        t0 = time.time()
        n_stores = 0

        for relpath in expected[kind]:
            store_path = chunk_dir / kind / relpath
            n_stores += 1

            n_bad = store_non_finite_count(store_path)
            if n_bad > 0:
                stores_with_non_finite.append((str(store_path), n_bad))

        print(f'- Decoded and checked for non-finite values in {kind}: {n_stores} stores, elapsed = {time.time() - t0:.2f} s')

    return stores_with_non_finite


if __name__ == '__main__':

    parser = argparse.ArgumentParser()
    parser.add_argument('--exp', required=True, help='Experiment name')
    parser.add_argument('--start_time', type=int, required=True)
    parser.add_argument('--end_time', type=int, required=True)
    args = parser.parse_args()

    print(f'Validating integrity (verify_mode={verify_mode})...')

    exp = experiments[args.exp]
    work_dir = Path(env['work_dir']) / exp['name']
    archive_dir = get_archive_dir(exp)

    chunk_idx = args.start_time // exp['time_chunk']
    chunk_name = f'chunk_{chunk_idx:03d}'

    to_archive_chunk_dir = work_dir / 'to_archive' / chunk_name
    archive_chunk_dir = archive_dir / chunk_name
    from_archive_chunk_dir = work_dir / 'from_archive' / chunk_name

    kinds = []
    if args.start_time >= exp['start_xy_c']:
        kinds.append('xy_c')
    if args.start_time >= exp['start_xy']:
        kinds.append('xy')
    if args.start_time >= exp['start_xz']:
        kinds.append('xz')
    if args.start_time >= exp['start_dump_c']:
        kinds.append('3d_c')

    # Raw files: (subdir, filenames, archive chunk dir, from_archive chunk dir).
    stats_file_time = args.start_time // 10**exp['iotimeprec']
    raw_groups = [
        ('stats', [stats_filename('rcemip_ii', stats_file_time)], archive_chunk_dir, from_archive_chunk_dir),
        ('logs', run_log_filenames(exp['short_name'], chunk_idx), archive_chunk_dir, from_archive_chunk_dir),
    ]

    if env['partition'] is not None and chunk_idx > 0:
        prev_chunk_name = f'chunk_{chunk_idx-1:03d}'
        raw_groups.append((
            'logs', post_log_filenames(exp['short_name'], chunk_idx-1),
            archive_dir / prev_chunk_name, work_dir / 'from_archive' / prev_chunk_name))

    if args.end_time % exp['restart_archive'] == 0 or args.end_time == exp['end_time']:
        file_time = args.end_time // 10**exp['iotimeprec']
        raw_groups.append(('checkpoint', checkpoint_filenames(file_time), archive_chunk_dir, from_archive_chunk_dir))

    backend = env['backend']()

    if verify_mode == 'download':
        check_name = 'Byte-identical check'
        mismatches = check_byte_identical(to_archive_chunk_dir, from_archive_chunk_dir, kinds, backend)
        for subdir, filenames, _, from_dir in raw_groups:
            mismatches += check_raw_files_byte_identical(work_dir, from_dir, subdir, filenames, backend)
        # Zarr checks run on the copy that came back from the archive.
        store_check_dir = from_archive_chunk_dir
    else:
        check_name = 'Archive hash check'
        mismatches = check_archived_hashes(to_archive_chunk_dir, archive_chunk_dir, kinds, backend)
        for subdir, filenames, arch_dir, _ in raw_groups:
            mismatches += check_raw_files_archived_hashes(work_dir, arch_dir, subdir, filenames, backend)
        # Hashes match the archive, so the local copy is equivalent.
        store_check_dir = to_archive_chunk_dir

    if mismatches:
        print(f'{check_name}: FAILED, {len(mismatches)} file(s) missing or different: {mismatches}...')
        raise ValueError(f'{len(mismatches)} file(s) missing or different in archive: {mismatches}')

    print(f'- {check_name}: PASSED...')

    stores_with_missing_chunks = check_no_missing_chunks(store_check_dir, kinds)

    if stores_with_missing_chunks:
        print(f'No-missing-chunks check: FAILED, {len(stores_with_missing_chunks)} store(s) incomplete: {stores_with_missing_chunks}...')
        raise ValueError(f'{len(stores_with_missing_chunks)} store(s) have missing chunks: {stores_with_missing_chunks}')

    print('- No-missing-chunks check: PASSED...')

    stores_with_non_finite = check_decode_finite(store_check_dir, kinds)

    if stores_with_non_finite:
        print(f'Decode/finite check: FAILED, {len(stores_with_non_finite)} store(s) contain non-finite values: {stores_with_non_finite}...')
        raise ValueError(f'{len(stores_with_non_finite)} store(s) contain non-finite values: {stores_with_non_finite}')

    print('- Decode/finite check: PASSED...')