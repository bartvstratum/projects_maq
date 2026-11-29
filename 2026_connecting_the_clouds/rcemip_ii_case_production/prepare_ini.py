import os
import glob
import argparse

from microhhpy.io import read_ini, save_ini
from definitions import experiments, env
from expected_output import vars_xy, vars_xz, vars_dump_c

"""
Parse cmd line arguments.
"""
parser = argparse.ArgumentParser()
parser.add_argument('--exp', required=True, help='Experiment name')
parser.add_argument('--start_time', type=int, required=True)
parser.add_argument('--end_time', type=int, required=True)
args = parser.parse_args()

exp = experiments[args.exp]
work_dir = os.path.abspath(os.path.join(env['work_dir'], exp['name']))


"""
Settings. What output is saved when?
"""
crosslist_xy = list(vars_xy)
crosslist_xz = list(vars_xz)
dumplist_coarse = list(vars_dump_c)


"""
Read base .ini file and set values.
"""
ini = read_ini(f'{work_dir}/rcemip_ii.ini.base')

ini['time']['starttime'] = args.start_time
ini['time']['endtime'] = args.end_time

# Determine wheter to trigger cross/dump output:
save_coarse_xy = args.start_time >= exp['start_xy_c']
save_native_xy = args.start_time >= exp['start_xy']
save_native_xz = args.start_time >= exp['start_xz']
save_coarse_3d = args.start_time >= exp['start_dump_c']

print('Updating .ini settings...')
if save_coarse_xy or save_native_xy or save_native_xz:
    print('- Enabling cross-sections (global)')
    ini['cross']['swcross'] = True

if save_coarse_xy:
    print('- Enabling coarse XY cross-sections')
    ini['cross']['crosslist_coarse'] = crosslist_xy
if save_native_xy:
    print('- Enabling native XY cross-sections')
    ini['cross']['crosslist'] = crosslist_xy
if save_native_xz:
    print('- Enabling native XZ cross-sections')
    ini['cross']['crosslist_ymean'] = crosslist_xz

if save_coarse_3d:
    print('- Enabling coarse 3D dumps')
    ini['dump']['swdump'] = True
    ini['dump']['dumplist_coarse'] = dumplist_coarse


"""
Write final .ini file.
"""
save_ini(ini, f'{work_dir}/rcemip_ii.ini')
