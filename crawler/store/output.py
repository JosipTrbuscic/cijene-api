import re
from csv import DictReader, DictWriter
from decimal import Decimal
from logging import getLogger
from os import makedirs
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from zipfile import ZipFile, ZIP_DEFLATED

from common.barcodes import normalize_barcode

from .cities import normalize_city
from .models import Store

logger = getLogger(__name__)

STORE_COLUMNS = [
    "store_id",
    "type",
    "address",
    "city",
    "zipcode",
]

PRODUCT_COLUMNS = [
    "product_id",
    "barcode",
    "name",
    "brand",
    "category",
    "unit",
    "quantity",
]

PRICE_COLUMNS = [
    "store_id",
    "product_id",
    "price",
    "unit_price",
    "best_price_30",
    "anchor_price",
    "special_price",
    "available",
    "special_sale_type",
    "anchor_price_date",
]


def transform_products(
    stores: list[Store],
) -> tuple[list[dict], list[dict], list[dict]]:
    """
    Transform store data into a structured format for CSV export.

    Args:
        stores: List of Store objects containing product data.

    Returns:
        Tuple containing:
            - List of store dictionaries with STORE_COLUMNS
            - List of product dictionaries with PRODUCT_COLUMNS
            - List of price dictionaries with PRICE_COLUMNS
    """
    store_list = []
    product_map = {}
    price_list = []

    def maybe(val: Decimal | None) -> Decimal | str:
        return val if val is not None else ""

    for store in stores:
        store_data = {
            "store_id": store.store_id,
            "type": store.store_type,
            "address": store.street_address,
            "city": normalize_city(store.city),
            "zipcode": store.zipcode or "",
        }
        store_list.append(store_data)

        for product in store.items:
            key = f"{store.chain}:{product.product_id}"
            if key not in product_map:
                product_map[key] = {
                    "barcode": normalize_barcode(product.barcode) or key,
                    "product_id": product.product_id,
                    "name": product.product,
                    "brand": product.brand,
                    "category": product.category,
                    "unit": product.unit,
                    "quantity": product.quantity,
                }
            price_list.append(
                {
                    "store_id": store.store_id,
                    "product_id": product.product_id,
                    "price": product.price,
                    "unit_price": maybe(product.unit_price),
                    "best_price_30": maybe(product.best_price_30),
                    "anchor_price": maybe(product.anchor_price),
                    "special_price": maybe(product.special_price),
                    "available": ""
                    if product.available is None
                    else int(product.available),
                    "special_sale_type": product.special_sale_type or "",
                    "anchor_price_date": product.anchor_price_date or "",
                }
            )

    return store_list, list(product_map.values()), price_list


def normalize_whitespace(value: str) -> str:
    """
    Normalize whitespace in a string by replacing multiple whitespace
    characters (spaces, tabs, newlines, etc.) with a single space.

    Args:
        value: String to normalize

    Returns:
        String with normalized whitespace
    """
    return re.sub(r"\s+", " ", value)


def save_csv(path: Path, data: list[dict], columns: list[str]):
    """
    Save data to a CSV file.

    Args:
        path: Path to the CSV file.
        data: List of dictionaries containing the data to save.
        columns: List of column names for the CSV file.
    """
    if not data:
        logger.warning(f"No data to save at {path}, skipping")
        return

    if set(columns) != set(data[0].keys()):
        raise ValueError(
            f"Column mismatch: expected {columns}, got {list(data[0].keys())}"
        )
        return

    with open(path, "w", newline="") as f:
        writer = DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in data:
            writer.writerow(
                {
                    k: normalize_whitespace(str(v).strip()) if v is not None else ""
                    for k, v in row.items()
                }
            )


def save_chain(chain_path: Path, stores: list[Store]):
    """
    Save retail chain data to CSV files.

    This function creates a directory for the retail chain and saves:

    * stores.csv - containing store information with STORE_COLUMNS
    * products.csv - containing product information with PRODUCT_COLUMNS
    * prices.csv - containing price information with PRICE_COLUMNS

    Args:
        chain_path: Path to the directory where CSV files will be saved
            (will be created if it doesn't exist).
        stores: List of Store objects containing product data.
    """

    makedirs(chain_path, exist_ok=True)
    store_list, product_list, price_list = transform_products(stores)

    # Sort data before writing to CSV
    store_list.sort(key=lambda x: str(x["store_id"]))
    product_list.sort(key=lambda x: str(x["product_id"]))
    price_list.sort(key=lambda x: (str(x["store_id"]), str(x["product_id"])))

    save_csv(chain_path / "stores.csv", store_list, STORE_COLUMNS)
    save_csv(chain_path / "products.csv", product_list, PRODUCT_COLUMNS)
    save_csv(chain_path / "prices.csv", price_list, PRICE_COLUMNS)


class ChainWriter:
    """
    Writes a chain's CSV files store by store, so a crawler doesn't have to
    hold every store's products in memory until the chain is done.

    `add()` takes one store, writes its price rows to a temporary part file
    and keeps only the small store and product tables. `finish()` then writes
    the same three files as `save_chain`, byte for byte: stores sorted by
    store_id, products by product_id (first one seen wins), prices by
    (store_id, product_id) with a stable sort.

    The part files live in a temporary directory next to the chain directory
    and are removed by `close()` (or by leaving the `with` block) whether or
    not `finish()` ran, so a failed crawl leaves nothing for the archive.
    """

    def __init__(self, chain_path: Path):
        self.chain_path = chain_path
        self._parts_dir: Path | None = None
        self._part_index: dict[str, int] = {}
        self._stores: list[dict] = []
        self._products: dict[str, dict] = {}
        self._product_ids: set[str] = set()
        self.n_prices = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def n_stores(self) -> int:
        return len(self._stores)

    @property
    def n_products(self) -> int:
        return len(self._product_ids)

    def _part_path(self, store_id: str) -> Path:
        if self._parts_dir is None:
            makedirs(self.chain_path.parent, exist_ok=True)
            self._parts_dir = Path(
                mkdtemp(
                    prefix=f".{self.chain_path.name}-parts-",
                    dir=self.chain_path.parent,
                )
            )
        # One part file per store_id; numbering keeps the file name safe
        # whatever characters the id contains.
        index = self._part_index.setdefault(store_id, len(self._part_index))
        return self._parts_dir / f"{index}.csv"

    def add(self, store: Store):
        """Write one store's prices to its part file and record the rest."""
        store_rows, product_rows, price_rows = transform_products([store])
        self._stores.extend(store_rows)

        for row in product_rows:
            self._product_ids.add(row["product_id"])
            self._products.setdefault(f"{store.chain}:{row['product_id']}", row)

        if price_rows:
            with open(self._part_path(str(store.store_id)), "a", newline="") as f:
                writer = DictWriter(f, fieldnames=PRICE_COLUMNS)
                writer.writerows(_format_row(row) for row in price_rows)
            self.n_prices += len(price_rows)

    def finish(self):
        """Write stores.csv, products.csv and prices.csv into chain_path."""
        makedirs(self.chain_path, exist_ok=True)

        store_list = sorted(self._stores, key=lambda x: str(x["store_id"]))
        product_list = sorted(
            self._products.values(), key=lambda x: str(x["product_id"])
        )
        save_csv(self.chain_path / "stores.csv", store_list, STORE_COLUMNS)
        save_csv(self.chain_path / "products.csv", product_list, PRODUCT_COLUMNS)

        prices_path = self.chain_path / "prices.csv"
        if not self._part_index:
            logger.warning(f"No data to save at {prices_path}, skipping")
            return

        with open(prices_path, "w", newline="") as out:
            writer = DictWriter(out, fieldnames=PRICE_COLUMNS)
            writer.writeheader()
            for store_id in sorted(self._part_index):
                with open(self._part_path(store_id), newline="") as f:
                    rows = list(DictReader(f, fieldnames=PRICE_COLUMNS))
                rows.sort(key=lambda x: x["product_id"])
                writer.writerows(rows)

    def close(self):
        if self._parts_dir is not None:
            rmtree(self._parts_dir, ignore_errors=True)
            self._parts_dir = None


def _format_row(row: dict) -> dict:
    """The cell formatting that save_csv applies, for rows written elsewhere."""
    return {
        k: normalize_whitespace(str(v).strip()) if v is not None else ""
        for k, v in row.items()
    }


def copy_archive_info(path: Path):
    archive_info = open(Path(__file__).parent / "archive-info.txt", "r").read()
    with open(path / "archive-info.txt", "w") as f:
        f.write(archive_info)


def create_archive(path: Path, output: Path):
    """
    Create a ZIP archive of price files for a given date.

    Args:
        path: Path to the directory to archive.
        output: Path to the output ZIP file.
    """
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=9) as zf:
        for file in path.rglob("*"):
            zf.write(file, arcname=file.relative_to(path))
