"""Direct launcher for the KN5 -> Automobilista 2 converter (no Blender required).

Examples:
  python kn5_to_ams2.py inspect "car.kn5"
  python kn5_to_ams2.py convert "car.kn5" "./out_mod" --name my_car
  python kn5_to_ams2.py import  "C:/.../my_ams2kit_project" "car.kn5" --apply-specs
"""
import sys
from ams2kit.kn5.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
