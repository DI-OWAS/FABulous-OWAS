"""A small in-memory OpenDB netlist for the optional-step script tests.

Models the connectivity the scripts edit (instances, pins, nets, ports, rows) and the
odb module functions they call, so a script's `main` runs without OpenROAD.
"""

# ruff: noqa: N802  # the fakes keep the camelCase names of the OpenDB API

from types import ModuleType, SimpleNamespace


class Box:
    """A rectangle like odb.Rect: (x1, y1, x2, y2)."""

    def __init__(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self.x1, self.y1, self.x2, self.y2 = x1, y1, x2, y2

    def xMin(self) -> int:
        return self.x1

    def yMin(self) -> int:
        return self.y1

    def xMax(self) -> int:
        return self.x2

    def yMax(self) -> int:
        return self.y2


class MTerm:
    """A master pin."""

    def __init__(self, name: str, io: str, sig: str = "SIGNAL") -> None:
        self.name, self.io, self.sig = name, io, sig

    def getName(self) -> str:
        return self.name

    def getIoType(self) -> str:
        return self.io

    def getSigType(self) -> str:
        return self.sig


class Master:
    """A cell master."""

    def __init__(
        self,
        name: str,
        mterms: list[MTerm],
        width: int = 100,
        height: int = 100,
        kind: str = "CORE",
    ) -> None:
        self.name, self.mterms = name, mterms
        self.width, self.height, self.kind = width, height, kind

    def getName(self) -> str:
        return self.name

    def getMTerms(self) -> list[MTerm]:
        return self.mterms

    def findMTerm(self, name: str) -> MTerm | None:
        return next((m for m in self.mterms if m.name == name), None)

    def getWidth(self) -> int:
        return self.width

    def getHeight(self) -> int:
        return self.height

    def getType(self) -> str:
        return self.kind


def buffer(
    name: str = "buf", a: str = "A", x: str = "X", width: int = 100, height: int = 100
) -> Master:
    """A one-input, one-output cell with supply pins."""
    return Master(
        name,
        [
            MTerm(a, "INPUT"),
            MTerm(x, "OUTPUT"),
            MTerm("VDD", "INOUT", "POWER"),
            MTerm("VSS", "INOUT", "GROUND"),
        ],
        width,
        height,
    )


class Net:
    """A net with its instance pins and ports."""

    def __init__(self, block: "Block", name: str, sig: str = "SIGNAL") -> None:
        self.block, self.name, self.sig = block, name, sig
        self.iterms: list[ITerm] = []
        self.bterms: list[BTerm] = []

    def getName(self) -> str:
        return self.name

    def getSigType(self) -> str:
        return self.sig

    def getITerms(self) -> list["ITerm"]:
        return list(self.iterms)

    def getBTerms(self) -> list["BTerm"]:
        return list(self.bterms)


class ITerm:
    """An instance pin."""

    def __init__(self, inst: "Inst", mterm: MTerm) -> None:
        self.inst, self.mterm = inst, mterm
        self.net: Net | None = None
        self.special = False

    def getInst(self) -> "Inst":
        return self.inst

    def getMTerm(self) -> MTerm:
        return self.mterm

    def getNet(self) -> Net | None:
        return self.net

    def getIoType(self) -> str:
        return self.mterm.io

    def isInputSignal(self) -> bool:
        return self.mterm.sig == "SIGNAL" and self.mterm.io == "INPUT"

    def isOutputSignal(self) -> bool:
        return self.mterm.sig == "SIGNAL" and self.mterm.io == "OUTPUT"

    def connect(self, net: Net) -> None:
        self.disconnect()
        self.net = net
        net.iterms.append(self)

    def disconnect(self) -> None:
        if self.net is not None:
            self.net.iterms.remove(self)
            self.net = None

    def setSpecial(self) -> None:
        self.special = True


class BTerm:
    """A tile port with its pin box."""

    def __init__(self, name: str, io: str, net: Net, box: Box) -> None:
        self.name, self.io, self.box = name, io, box
        self.net: Net | None = None
        self.connect(net)

    def getName(self) -> str:
        return self.name

    def getIoType(self) -> str:
        return self.io

    def getNet(self) -> Net | None:
        return self.net

    def getBBox(self) -> Box:
        return self.box

    def connect(self, net: Net) -> None:
        if self.net is not None:
            self.net.bterms.remove(self)
        self.net = net
        net.bterms.append(self)


class Inst:
    """A placed or unplaced cell instance."""

    def __init__(self, block: "Block", name: str, master: Master) -> None:
        self.block, self.name, self.master = block, name, master
        self.iterms = [ITerm(self, m) for m in master.mterms]
        self.x = self.y = 0
        self.status = "NONE"
        self.orient = "R0"
        self.dont_touch = False

    def getName(self) -> str:
        return self.name

    def getMaster(self) -> Master:
        return self.master

    def getITerms(self) -> list[ITerm]:
        return list(self.iterms)

    def findITerm(self, name: str) -> ITerm | None:
        return next((t for t in self.iterms if t.mterm.name == name), None)

    def getLocation(self) -> tuple[int, int]:
        return self.x, self.y

    def setLocation(self, x: int, y: int) -> None:
        self.x, self.y = x, y

    def getBBox(self) -> Box:
        return Box(
            self.x, self.y, self.x + self.master.width, self.y + self.master.height
        )

    def isPlaced(self) -> bool:
        return self.status != "NONE"

    def isFixed(self) -> bool:
        return self.status in ("FIRM", "LOCKED", "COVER")

    def setPlacementStatus(self, status: str) -> None:
        self.status = status

    def setOrient(self, orient: str) -> None:
        self.orient = orient

    def setDoNotTouch(self, value: bool) -> None:
        self.dont_touch = value


class Site:
    """A row site."""

    def __init__(self, width: int, height: int) -> None:
        self.width, self.height = width, height

    def getWidth(self) -> int:
        return self.width

    def getHeight(self) -> int:
        return self.height


class Row:
    """A cell row of whole sites."""

    def __init__(  # noqa: PLR0913  # the fields of odb.dbRow.create
        self,
        block: "Block",
        name: str,
        site: Site,
        x: int,
        y: int,
        orient: str,
        n_sites: int,
    ) -> None:
        self.block, self.name, self.site, self.x, self.y = block, name, site, x, y
        self.orient, self.n_sites = orient, n_sites

    def getSite(self) -> Site:
        return self.site

    def getOrient(self) -> str:
        return self.orient

    def getBBox(self) -> Box:
        return Box(
            self.x,
            self.y,
            self.x + self.n_sites * self.site.width,
            self.y + self.site.height,
        )


class Block:
    """The design block."""

    def __init__(self, die: Box, dbu: int = 1000) -> None:
        self.die, self.core, self.dbu = die, die, dbu
        self.insts: list[Inst] = []
        self.nets: list[Net] = []
        self.bterms: list[BTerm] = []
        self.rows: list[Row] = []
        self.blockages: list[SimpleNamespace] = []

    def getDieArea(self) -> Box:
        return self.die

    def getCoreArea(self) -> Box:
        return self.core

    def setCoreArea(self, box: Box) -> None:
        self.core = box

    def getDbUnitsPerMicron(self) -> int:
        return self.dbu

    def getInsts(self) -> list[Inst]:
        return list(self.insts)

    def getNets(self) -> list[Net]:
        return list(self.nets)

    def getBTerms(self) -> list[BTerm]:
        return list(self.bterms)

    def getRows(self) -> list[Row]:
        return list(self.rows)

    def getBlockages(self) -> list[SimpleNamespace]:
        return list(self.blockages)

    def findNet(self, name: str) -> Net | None:
        return next((n for n in self.nets if n.name == name), None)

    def findInst(self, name: str) -> Inst | None:
        return next((i for i in self.insts if i.name == name), None)

    def findBTerm(self, name: str) -> BTerm | None:
        return next((b for b in self.bterms if b.name == name), None)

    # builders for the tests

    def row(self, site: Site, x: int, y: int, orient: str, n_sites: int) -> Row:
        """Add a cell row."""
        return _row_create(
            self,
            f"ROW_{len(self.rows)}",
            site,
            x,
            y,
            orient,
            "HORIZONTAL",
            n_sites,
            site.width,
        )

    def net(self, name: str, sig: str = "SIGNAL") -> Net:
        """Return the net `name`, created on first use."""
        found = self.findNet(name)
        return found if found is not None else _net_create(self, name, sig)

    def port(self, name: str, io: str, net: str, box: Box) -> BTerm:
        """Add a port on net `net` with its pin box."""
        bt = BTerm(name, io, self.net(net), box)
        self.bterms.append(bt)
        return bt

    def place(
        self,
        name: str,
        master: Master,
        at: tuple[int, int] | None = None,
        status: str = "PLACED",
        **pins: str,
    ) -> Inst:
        """Add an instance (placed at `at`, else unplaced) with pins on named nets."""
        inst = _inst_create(self, master, name)
        if at is not None:
            inst.setLocation(*at)
            inst.setPlacementStatus(status)
        for pin, net in pins.items():
            inst.findITerm(pin).connect(self.net(net))
        return inst


class Db:
    """The database: masters and the technology."""

    def __init__(self, masters: list[Master], grid: int = 5) -> None:
        self.masters = {m.name: m for m in masters}
        self.tech = SimpleNamespace(getManufacturingGrid=lambda: grid)

    def findMaster(self, name: str) -> Master | None:
        return self.masters.get(name)

    def getTech(self) -> SimpleNamespace:
        return self.tech


def _inst_create(block: Block, master: Master, name: str) -> Inst:
    if block.findInst(name) is not None:
        raise ValueError(f"instance {name} exists")
    inst = Inst(block, name, master)
    block.insts.append(inst)
    return inst


def _inst_destroy(inst: Inst) -> None:
    for it in inst.iterms:
        it.disconnect()
    inst.block.insts.remove(inst)


def _net_create(block: Block, name: str, sig: str = "SIGNAL") -> Net:
    if block.findNet(name) is not None:
        raise ValueError(f"net {name} exists")
    net = Net(block, name, sig)
    block.nets.append(net)
    return net


def _net_destroy(net: Net) -> None:
    net.block.nets.remove(net)


def _row_create(  # noqa: PLR0913  # mirrors odb.dbRow.create
    block: Block,
    name: str,
    site: Site,
    x: int,
    y: int,
    orient: str,
    _direction: str,
    n_sites: int,
    spacing: int,
) -> Row:
    if spacing != site.width:
        raise ValueError("rows with gaps between sites are not modelled")
    row = Row(block, name, site, x, y, orient, n_sites)
    block.rows.append(row)
    return row


def _row_destroy(row: Row) -> None:
    row.block.rows.remove(row)


fake_odb = SimpleNamespace(
    Rect=Box,
    dbInst=SimpleNamespace(create=_inst_create, destroy=_inst_destroy),
    dbInst_create=_inst_create,
    dbInst_destroy=_inst_destroy,
    dbNet=SimpleNamespace(create=_net_create, destroy=_net_destroy),
    dbNet_create=_net_create,
    dbRow=SimpleNamespace(create=_row_create, destroy=_row_destroy),
)


def run(module: ModuleType, block: Block, db: Db, **options: object) -> None:
    """Run a script's `main` on the fake netlist (bypasses click and the ODB reader)."""
    main = module.main.callback.__wrapped__
    odb, module.odb = module.odb, fake_odb
    try:
        main(reader=SimpleNamespace(block=block, db=db), **options)
    finally:
        module.odb = odb
