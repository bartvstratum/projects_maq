import os
import re
import sys
import shutil
import argparse
import subprocess

import numpy as np

from definitions import experiments, env
from expected_output import stats_filename

script_dir = os.path.dirname(os.path.abspath(__file__))


"""
Parse cmd line arguments.
"""
parser = argparse.ArgumentParser()
parser.add_argument('--exp', required=True, help='Experiment name')
parser.add_argument('--start_time', type=int, default=0)
parser.add_argument('--no_post', action='store_true', help='Only run simulations, skip post-processing (convert/archive/validate/cleanup)')
args = parser.parse_args()

"""
Experiment settings.
"""
exp = experiments[args.exp]

# Short name used for identifying runs in SLURM queue. 4 chars + _r/_p + chunk id.
identifier = exp['short_name']
if len(identifier) > 4:
    raise Exception('SLURM identifier needs to be short, max 4 chars')

# Local short-cuts.
total_time = exp['end_time']
time_chunk = exp['time_chunk']
wc_time = exp['wc_time']
work_dir = os.path.abspath(os.path.join(env['work_dir'], exp['name']))

npx = exp['npx']
npy = exp['npy']

account = env['project']
partition = env['partition']
post_partition = env['post_partition']
post_cpus = exp['post_cpus']
post_mem = exp.get('post_mem')
post_wc_time = exp['post_wc_time']
lfs_c = env['lfs_c']
lfs_s = env['lfs_s']
env_setup = env['env_setup']

if time_chunk % exp['restart_freq'] != 0:
    raise Exception('Time chunk needs to be a multiple of the restart frequency')
if exp['restart_archive'] % time_chunk != 0:
    raise Exception('Restart archive frequency needs to be a multiple of the time chunk')
if args.start_time % time_chunk != 0:
    raise Exception('Start time needs to be a multiple of the time chunk')

restart_file = f'{work_dir}/time.{args.start_time // 10**exp["iotimeprec"]:07d}'
if args.start_time > 0 and not os.path.exists(restart_file):
    raise Exception(f'Restart file {restart_file} does not exist')


def check_restart_leftovers():
    """
    On restart, find files in `work_dir` with a timestamp (7+ digit, dot-delimited
    group, e.g. `thl.xy.000.0007200` or `rcemip_ii.default.0007200.nc`) newer than the
    restart time. These are leftovers from a previous (failed) run, and are optionally
    moved to `work_dir/backup_restart`.
    """
    time_pattern = re.compile(r'(?:^|\.)(\d{7,})(?=\.|$)')
    start_file_time = args.start_time // 10**exp['iotimeprec']

    # Files at exactly the restart time are restart files / output of the previous
    # chunk, and must stay. Exception: the stats file of the new chunk, which is
    # named after its start time (partial leftover from a failed attempt).
    start_stats_file = stats_filename('rcemip_ii', start_file_time)

    leftovers = []
    for name in sorted(os.listdir(work_dir)):
        if not os.path.isfile(os.path.join(work_dir, name)):
            continue
        times = time_pattern.findall(name)
        if (times and int(times[-1]) > start_file_time) or name == start_stats_file:
            leftovers.append(name)

    if not leftovers:
        return

    backup_dir = os.path.join(work_dir, 'backup_restart')

    print(f'Found {len(leftovers)} leftover file(s) from a previous run (timestamp > {start_file_time:07d}, or {start_stats_file}) in {work_dir}:')
    for name in leftovers[:20]:
        print(f'  {name}')
    if len(leftovers) > 20:
        print(f'  ... and {len(leftovers)-20} more')

    while True:
        answer = input(f'Move these files to {backup_dir}? [y]es / [n]o, continue / [a]bort: ').strip().lower()
        if answer in ('y', 'n', 'a'):
            break

    if answer == 'a':
        sys.exit('Aborted.')
    if answer == 'n':
        return

    os.makedirs(backup_dir, exist_ok=True)
    collisions = [name for name in leftovers if os.path.exists(os.path.join(backup_dir, name))]
    if collisions:
        raise Exception(f'{len(collisions)} file(s) already exist in {backup_dir} (e.g. {collisions[0]}), not overwriting.')

    for name in leftovers:
        shutil.move(os.path.join(work_dir, name), os.path.join(backup_dir, name))
    print(f'Moved {len(leftovers)} file(s) to {backup_dir}')


if args.start_time > 0:
    check_restart_leftovers()

crm_init_cmd = ''
if exp['sw_crm_init']:
    for name in ['thl', 'qt', 'u', 'v', 'w']:
        crm_init_cmd += f'mv {name}.0000000_3d {name}.0000000\n'


"""
Spawn simulations chunks, daisy-chained through their SLURM IDs.
"""
n_chunks = int(np.ceil(total_time / time_chunk))

print(f'Dividing {total_time} into {n_chunks} runs of {time_chunk}...')

previous_job_id = None
previous_post_job_id = None

for i in range(args.start_time // time_chunk, n_chunks):
    start_time = i * time_chunk
    end_time = (i+1) * time_chunk
    end_time = min(end_time, total_time)

    run_name = f'{identifier}_r{i:02d}'
    post_name = f'{identifier}_p{i:02d}'
    convert_cmd = f'python -u {script_dir}/convert_bin_to_zarr.py --exp={args.exp} --start_time={start_time} --end_time={end_time}\n'
    archive_cmd = f'python -u {script_dir}/archive.py --exp={args.exp} --start_time={start_time} --end_time={end_time}\n'
    validate_cmd = f'python -u {script_dir}/validate_integrity.py --exp={args.exp} --start_time={start_time} --end_time={end_time}\n'
    cleanup_cmd = f'python -u {script_dir}/cleanup.py --exp={args.exp} --start_time={start_time} --end_time={end_time}\n'

    def create_slurm_script():
        """
        Create and submit SLURM script.
        """
        global previous_job_id, previous_post_job_id

        slurm_script = f'{work_dir}/run_{i}.slurm'
        with open(slurm_script, 'w') as f:

            f.write(f'#!/bin/bash\n\n')
            if account is not None:
                f.write(f'#SBATCH --account={account}\n')
            f.write(f'#SBATCH --job-name={run_name}\n')
            f.write(f'#SBATCH --output={work_dir}/{run_name}.stdout\n')
            f.write(f'#SBATCH --error={work_dir}/{run_name}.stderr\n')
            f.write(f'#SBATCH --mail-type=FAIL\n')
            f.write(f'#SBATCH --mail-user=lumi@cloudysky.cc\n')
            f.write(f'#SBATCH --partition={partition}\n')
            f.write(f'#SBATCH --ntasks={npx*npy}\n')
            if partition == 'gpu_h100' or partition == 'gpu_a100':
                f.write(f'#SBATCH --cpus-per-task=16\n')
                f.write(f'#SBATCH --gpus-per-node=1\n')
            else:
                f.write(f'#SBATCH --cpus-per-task=1\n')
            f.write(f'#SBATCH --ntasks-per-core=1\n')
            if partition == 'standard':
                f.write(f'#SBATCH --mem=224G\n')
            f.write(f'#SBATCH --time={wc_time}\n\n')

            f.write(f'source {env_setup}\n\n')

            f.write(f'set -euo pipefail\n\n')

            f.write(f'cd {work_dir}\n\n')

            f.write(f'python {script_dir}/prepare_ini.py --exp={args.exp} --start_time={start_time} --end_time={end_time}\n\n')

            if partition == 'standard':
                f.write('export FI_CXI_RX_MATCH_MODE=hybrid\n\n')

            if lfs_c is not None and lfs_s is not None:
                f.write(f'lfs setstripe -c {lfs_c} -S {lfs_s} {work_dir}\n\n')

            if start_time == 0:
                f.write(f'echo "Starting microhh init..."\n')
                f.write(f'srun ./microhh init rcemip_ii\n')
                f.write(crm_init_cmd)
            f.write(f'echo "Starting microhh run..."\n')
            f.write(f'srun ./microhh run rcemip_ii\n\n')

            f.write(f'mv rcemip_ii.out {run_name}.out\n\n')

            # TODO: archiving.

        """
        Submit SLURM script, daisy-chained onto the previous chunk with `afterok`.
        """
        sbatch_cmd = ['sbatch', '--parsable']
        if previous_job_id is not None:
            sbatch_cmd.append(f'--dependency=afterok:{previous_job_id}')
        sbatch_cmd.append(slurm_script)

        result = subprocess.run(sbatch_cmd, capture_output=True, text=True, check=True)
        previous_job_id = result.stdout.strip()

        print(f'Submitted chunk {i} ({run_name}) as job {previous_job_id}')

        if args.no_post:
            return

        """
        Create and submit post-processing SLURM script, daisy-chained onto the
        run job (`afterok`) that produced its input. Always run, even without
        active cross/dump flags, since the stats file is archived every chunk.
        """
        post_script = f'{work_dir}/post_{i}.slurm'
        with open(post_script, 'w') as f:

            f.write(f'#!/bin/bash\n\n')
            if account is not None:
                f.write(f'#SBATCH --account={account}\n')
            f.write(f'#SBATCH --job-name={post_name}\n')
            f.write(f'#SBATCH --output={work_dir}/{post_name}.stdout\n')
            f.write(f'#SBATCH --error={work_dir}/{post_name}.stderr\n')
            f.write(f'#SBATCH --mail-type=FAIL\n')
            f.write(f'#SBATCH --mail-user=lumi@cloudysky.cc\n')
            f.write(f'#SBATCH --partition={post_partition}\n')
            f.write(f'#SBATCH --ntasks=1\n')
            f.write(f'#SBATCH --cpus-per-task={post_cpus}\n')
            if post_mem is not None:
                f.write(f'#SBATCH --mem={post_mem}\n')
            f.write(f'#SBATCH --time={post_wc_time}\n\n')

            f.write(f'source {env_setup}\n\n')

            f.write(f'set -euo pipefail\n\n')

            f.write(f'cd {work_dir}\n\n')

            f.write(convert_cmd)
            f.write(archive_cmd)
            f.write(validate_cmd)
            if exp['cleanup']:
                f.write(cleanup_cmd)

        post_dependency = f'afterok:{previous_job_id}'
        if previous_post_job_id is not None:
            post_dependency += f':{previous_post_job_id}'

        post_sbatch_cmd = ['sbatch', '--parsable', f'--dependency={post_dependency}', post_script]
        post_result = subprocess.run(post_sbatch_cmd, capture_output=True, text=True, check=True)
        previous_post_job_id = post_result.stdout.strip()

        print(f'Submitted post-processing for chunk {i} as job {previous_post_job_id}')


    def create_bash_script():
        """
        Create simple bash script for local testing.
        """
        mhh_cmd = './microhh' if npx*npy == 1 else f'mpiexec -n {npx*npy} ./microhh'

        bash_script = f'{work_dir}/run_{i}.sh'
        with open(bash_script, 'w') as f:

            f.write(f'#!/bin/bash\n\n')
            f.write(f'set -euo pipefail\n\n')
            f.write(f'cd {work_dir}\n\n')
            f.write(f'python {script_dir}/prepare_ini.py --exp={args.exp} --start_time={start_time} --end_time={end_time}\n\n')
            if start_time == 0:
                f.write(f'echo "Starting microhh init..."\n')
                f.write(f'{mhh_cmd} init rcemip_ii >> {run_name}.stdout 2>> {run_name}.stderr\n')
                f.write(crm_init_cmd)
            f.write(f'echo "Starting microhh run..."\n')
            f.write(f'{mhh_cmd} run rcemip_ii >> {run_name}.stdout 2>> {run_name}.stderr\n\n')

            f.write(f'mv rcemip_ii.out {run_name}.out\n\n')

            if not args.no_post:
                f.write(convert_cmd)
                f.write(archive_cmd)
                f.write(validate_cmd)
                if exp['cleanup']:
                    f.write(cleanup_cmd)

        os.chmod(bash_script, 0o755)


    if partition is None:
        create_bash_script()
    else:
        create_slurm_script()
