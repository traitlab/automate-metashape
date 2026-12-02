#!/bin/bash
# Orthomosaic of a drone mission built on the DJI Terra lidar DSM instead of a photogrammetric one.
#
#   1. main.py creates the project, adds the photos (with the PPK _POS.txt reference) and aligns them.
#      sbl.yml has depth maps, point cloud, DEM and orthomosaic disabled, so it stops after alignment.
#   2. run_task.py imports the lidar DSM into that project, builds and exports the orthomosaic,
#      using the buildOrthomosaic parameters of the same sbl.yml.
#   3. The exported orthomosaic is converted to a COG, as main.py does for its own products.
#
# Usage: bash config/sbl/sbl_lidar_ortho.sh [path/to/config.yml] [path/to/dsm.tif]
# REPO must point at a checkout that has the import_dem task in scripts/run_task.py (antocg-dev).
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CONFIG=$(realpath "${1:-$SCRIPT_DIR/sbl.yml}")
DSM=${2:-/mnt/nfs/conrad/labolaliberte_data/terra/2026/20260527_sblgeante_l2/20260527_sblgeante_l2_dsm.cog.tif}
REPO=${REPO:-$HOME/GitHub/automate-metashape-dev}

# Conda's activate.d hooks (e.g. geotiff) read unset variables, so nounset is off while activating.
set +u
source ~/miniconda3/bin/activate
conda activate metashape
set -u
cd "$REPO"

# Project-level values come from the yml, so it stays the single source for the mission.
read -r MISSION_ID PROJECT_PATH OUTPUT_PATH PROJECT_CRS < <(python - "$CONFIG" <<'EOF'
import sys, yaml
c = yaml.safe_load(open(sys.argv[1]))
project = c["project_path"].rstrip("/")
print(c["mission_id"], project, c["output_path"] or project + "/metashape", c["project_crs"])
EOF
)

[ -f "$DSM" ] || { echo "DSM not found: $DSM" >&2; exit 1; }

echo "== 1/3 Create project and align photos ($MISSION_ID)"
python main.py -c "$CONFIG"

# main.py names the project <mission_id>_<timestamp>.psx; take the one it just wrote.
PROJECT=$(ls -t "$PROJECT_PATH/${MISSION_ID}"_*.psx | head -n 1)
echo "   project: $PROJECT"

echo "== 2/3 Import lidar DSM, build and export orthomosaic and report"
# export_report runs last so the report shows the imported DSM and the orthomosaic. It overwrites
# the alignment-only <mission_id>_report.pdf that main.py writes at the end of step 1.
python scripts/run_task.py \
    --project "$PROJECT" \
    --config-file "$CONFIG" \
    --task import_dem --dem "$DSM" \
    --task build_orthomosaic --task export_ortho --task export_report \
    --crs "$PROJECT_CRS" \
    --output "$OUTPUT_PATH"

echo "== 3/3 Convert to COG"
python -c "import sys; from src.ms_lib.export import export_cogs; export_cogs(sys.argv[1], sys.argv[2])" \
    "$OUTPUT_PATH" "$MISSION_ID"

echo "Done: $OUTPUT_PATH/${MISSION_ID}_rgb.tif"
