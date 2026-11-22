from decimal import Decimal

from crawler.store.base import BaseCrawler
from crawler.store.models import Product, Store
from crawler.store.output import ChainWriter, save_chain


def _product(product_id: str, name: str = "Mlijeko", price: str = "1.29") -> Product:
    return Product(
        product=name,
        product_id=product_id,
        brand="Dukat",
        quantity="1",
        unit="l",
        price=Decimal(price),
        unit_price=Decimal(price),
        barcode="3850102030405",
        category="Mlijeko",
        available=True,
    )


def _stores() -> list[Store]:
    def store(store_id, items, address="Ulica  1\n"):
        return Store(
            chain="konzum",
            store_id=store_id,
            name=f"Konzum {store_id}",
            store_type="super",
            city="Zagreb",
            street_address=address,
            items=items,
        )

    return [
        # Out of store_id order, as a crawler's sweeps finish them.
        store("0760", [_product("30"), _product("4"), _product("100")]),
        store("0453", [_product("4", name="Mlijeko 2.8%"), _product("7", price="2.00")]),
        # The same store_id twice: its rows interleave by product_id.
        store("0760", [_product("5"), _product("31")], address="Druga 2"),
        store("1000", []),
        store("0001", [_product("7", name="Jogurt")]),
    ]


def _files(path):
    return {name: (path / name).read_bytes() for name in ("stores.csv", "products.csv", "prices.csv")}


def test_chain_writer_matches_save_chain(tmp_path):
    save_chain(tmp_path / "old" / "konzum", _stores())

    with ChainWriter(tmp_path / "new" / "konzum") as writer:
        for store in _stores():
            writer.add(store)
        writer.finish()

    assert _files(tmp_path / "new" / "konzum") == _files(tmp_path / "old" / "konzum")
    assert (writer.n_stores, writer.n_products, writer.n_prices) == (5, 6, 8)


def test_chain_writer_removes_its_part_files(tmp_path):
    with ChainWriter(tmp_path / "konzum") as writer:
        writer.add(_stores()[0])
        # No finish(): a crawl that failed half-way.
    assert list(tmp_path.iterdir()) == []


def test_emit_store_hands_off_and_drops_items():
    crawler = BaseCrawler.__new__(BaseCrawler)
    crawler.store_sink = None
    store = _stores()[0]

    crawler.emit_store(store)  # no sink: nothing happens
    assert len(store.items) == 3

    got = []
    crawler.store_sink = lambda s: got.append(len(s.items))
    crawler.emit_store(store)
    assert got == [3]
    assert store.items == []
