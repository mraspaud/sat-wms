"""Build a sat-wms CSV catalogue from GeoTIFF files and a trollsift filename pattern."""
import csv
import sys
from datetime import datetime
from pathlib import Path

import rasterio
from trollsift import Parser


def _parse_filename(fname: str, pattern: str, time_key: str, product_key: str) -> tuple[str, datetime]:
    """Extract product name and timestamp from a filename using a trollsift pattern."""
    parsed = Parser(pattern).parse(fname)
    return parsed[product_key], parsed[time_key]


def _geotiff_srid(filepath: str) -> int:
    """Return the EPSG code of a GeoTIFF's CRS."""
    with rasterio.open(filepath) as ds:
        return ds.crs.to_epsg()


def _geotiff_bounds_wkt(filepath: str) -> str:
    """Return the bounding box of a GeoTIFF as a WKT polygon."""
    with rasterio.open(filepath) as ds:
        b = ds.bounds
    return (
        f"POLYGON(({b.left} {b.bottom},{b.left} {b.top},"
        f"{b.right} {b.top},{b.right} {b.bottom},{b.left} {b.bottom}))"
    )


def build_row(
    filepath: str,
    pattern: str,
    time_key: str = "start_time",
    product_key: str = "product_name",
) -> dict:
    """Build a single CSV row dict for one GeoTIFF file."""
    fname = Path(filepath).name
    product_name, time = _parse_filename(fname, pattern, time_key, product_key)
    return {
        "product_name": product_name,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "srid": _geotiff_srid(filepath),
        "geom_wkt": _geotiff_bounds_wkt(filepath),
        "filename": filepath,
    }


def main() -> None:
    """Entry point: parse CLI args, write CSV to stdout or file."""
    import argparse

    parser = argparse.ArgumentParser(description="Build a sat-wms CSV catalogue from GeoTIFF files.")
    parser.add_argument("pattern", help="Trollsift filename pattern (e.g. '{start_time:%%Y%%m%%d_%%H%%M}_{product_name}.tif')")
    parser.add_argument("files", nargs="+", help="GeoTIFF files to catalogue")
    parser.add_argument("--output", "-o", default="-", help="Output CSV path (default: stdout)")
    parser.add_argument("--time-key", default="start_time", help="Pattern key for the timestamp (default: start_time)")
    parser.add_argument("--product-key", default="product_name", help="Pattern key for the product name (default: product_name)")
    args = parser.parse_args()

    fieldnames = ["product_name", "time", "srid", "geom_wkt", "filename"]
    out = sys.stdout if args.output == "-" else open(args.output, "w", newline="")  # noqa: SIM115
    try:
        writer = csv.DictWriter(out, fieldnames=fieldnames)
        writer.writeheader()
        for fp in args.files:
            writer.writerow(build_row(fp, args.pattern, args.time_key, args.product_key))
    finally:
        if out is not sys.stdout:
            out.close()


if __name__ == "__main__":
    main()
