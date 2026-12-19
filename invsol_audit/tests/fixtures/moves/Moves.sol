// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

contract Moves {
    uint256 public pending;
    uint256 public total;

    function add(uint256 amount) external {
        require(amount != 0);
        pending += amount;
    }

    function settle() external {
        require(pending > 0);
        _settle();
    }

    function _settle() private {
        uint256 amount = pending;
        pending = 0;
        total += amount;
    }
}

contract Counter {
    uint256 public count;
    uint256 public total;

    function bump() external {
        unchecked {
            count++;
        }
    }

    function add(uint256 amount) external {
        unchecked {
            total += amount;
        }
    }
}

contract Threshold {
    uint256 public members;
    uint256 public threshold;

    function join() external {
        members += 1;
    }

    function setThreshold(uint256 t) external {
        require(t <= members);
        require(t >= 1);
        threshold = t;
    }

    function leave() external {
        require(members - 1 >= threshold);
        members -= 1;
    }
}

contract AsmPay {
    uint256 public pending;
    uint256 public total;
    address public token;

    function deposit(uint256 amount) external {
        pending += amount;
    }

    function settle() external {
        uint256 amount = pending;
        pending = 0;
        total += amount;
        address target = token;
        assembly {
            let ok := call(gas(), target, 0, 0, 0, 0, 0)
        }
    }
}

library StorageSlot {
    struct Uint256Slot {
        uint256 value;
    }

    function getUint256Slot(bytes32 slot) internal pure returns (Uint256Slot storage r) {
        assembly {
            r.slot := slot
        }
    }
}

abstract contract Guard {
    bytes32 private constant SLOT = 0x9b779b17422d0df92223018b32b4d1fa46e071723d6817e2486d003becc55f00;

    modifier nonReentrant() {
        require(StorageSlot.getUint256Slot(SLOT).value != 2);
        StorageSlot.getUint256Slot(SLOT).value = 2;
        _;
        StorageSlot.getUint256Slot(SLOT).value = 1;
    }
}

contract GuardedPay is Guard {
    uint256 public pending;
    uint256 public total;
    address public token;

    function deposit(uint256 amount) external nonReentrant {
        pending += amount;
    }

    function settle() external nonReentrant {
        uint256 amount = pending;
        pending = 0;
        total += amount;
        address target = token;
        assembly {
            let ok := call(gas(), target, 0, 0, 0, 0, 0)
        }
    }
}

contract Rewards {
    uint256 public duration = 7 days;
    uint256 public finish;
    uint256 public updated;

    function notify() external {
        updated = block.timestamp;
        finish = block.timestamp + duration;
    }
}

abstract contract Vault {
    uint256 public stored;

    function deposit(uint256 assets) public virtual returns (uint256 shares) {
        shares = assets;
        afterDeposit(assets);
    }

    function afterDeposit(uint256 assets) internal virtual {}
}

contract SyncedVault is Vault {
    uint256 public synced;

    modifier sync() {
        synced = block.timestamp;
        _;
    }

    function afterDeposit(uint256 assets) internal override {
        stored += assets;
    }

    function deposit(uint256 assets) public override sync returns (uint256 shares) {
        return super.deposit(assets);
    }
}

library Least {
    function min(uint256 a, uint256 b) internal pure returns (uint256) {
        return a < b ? a : b;
    }
}

contract Accrual {
    uint256 public finish;
    uint256 public updated;
    uint256 public duration = 7 days;
    uint256 public staked;

    function applicable() public view returns (uint256) {
        return Least.min(block.timestamp, finish);
    }

    modifier update() {
        updated = applicable();
        _;
    }

    function stake(uint256 amount) external update {
        staked += amount;
    }

    function notify() external update {
        updated = block.timestamp;
        finish = block.timestamp + duration;
    }
}

contract Deep {
    uint256 public stored;
    uint256 public factor = 2;

    function d0(uint256 a) internal view returns (uint256) {
        return d1(a) + 1;
    }

    function d1(uint256 a) internal view returns (uint256) {
        return d2(a) + 1;
    }

    function d2(uint256 a) internal view returns (uint256) {
        return d3(a) + 1;
    }

    function d3(uint256 a) internal view returns (uint256) {
        return d4(a) + 1;
    }

    function d4(uint256 a) internal view returns (uint256) {
        return d5(a) + 1;
    }

    function d5(uint256 a) internal view returns (uint256) {
        return d6(a) + 1;
    }

    function d6(uint256 a) internal view returns (uint256) {
        return d7(a) + 1;
    }

    function d7(uint256 a) internal view returns (uint256) {
        return a * factor;
    }

    function put(uint256 a) external returns (uint256 r) {
        stored = a;
        r = d0(a);
    }
}

contract Many {
    uint256 public count;
    uint256 public mark;
    address public target;
    uint256 public v1;
    uint256 public v2;
    uint256 public v3;
    uint256 public v4;
    uint256 public v5;
    uint256 public v6;
    uint256 public v7;
    uint256 public v8;
    uint256 public v9;
    uint256 public v10;

    function f1(uint256 x) external { v1 = x; }
    function f2(uint256 x) external { v2 = x; }
    function f3(uint256 x) external { v3 = x; }
    function f4(uint256 x) external { v4 = x; }
    function f5(uint256 x) external { v5 = x; }
    function f6(uint256 x) external { v6 = x; }
    function f7(uint256 x) external { v7 = x; }
    function f8(uint256 x) external { v8 = x; }
    function f9(uint256 x) external { v9 = x; }
    function f10(uint256 x) external { v10 = x; }

    function bump(uint256 a) public returns (bool) {
        mark = a;
        (bool ok, ) = target.call("");
        require(ok);
        return true;
    }

    function bumpAll() external returns (bool) {
        uint256 all = v1 + v2;
        bump(all);
        return true;
    }

    function bumpTwo() external {
        bump(2);
    }
}

contract Sale {
    uint256 public minted;
    uint256 public cap = 100;
    uint256 public limit = 50;
    bool public limited;
    bool public freeMint;
    address public owner;
    mapping(address => uint256) public allowance;
    address[] public buyers;

    function totalSupply() public view returns (uint256) {
        return minted;
    }

    function mint(uint256 quantity) external {
        uint256 ts = totalSupply();
        if (limited) {
            require(ts + quantity <= limit);
        }
        require(ts + quantity <= cap);
        if (freeMint) {
            require(msg.sender == owner);
        }
        minted += quantity;
    }

    function claim() external {
        require(allowance[msg.sender] > 0);
        allowance[msg.sender] = allowance[msg.sender] - 1;
    }

    function join() external {
        require(buyers.length <= 3);
        buyers.push(msg.sender);
    }
}

contract Batch {
    uint256 public next;
    uint256 public immutable cap;

    constructor() {
        cap = 1000;
    }

    function mint(address to, uint256 quantity) external {
        require(next + quantity <= cap);
        uint256 updated = next;
        for (uint256 i = 0; i < quantity; i++) {
            (bool ok, ) = to.call("");
            require(ok);
            updated++;
        }
        next = updated;
    }
}

library Units {
    address internal constant SENDER = address(1);
    uint256 internal constant UNIT = 56;
}

contract Router {
    struct Params {
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint256 deadline;
    }

    struct CallbackData {
        uint256 extra;
        address payer;
    }

    uint256 public last;

    function _blockTimestamp() internal view returns (uint256) {
        return block.timestamp;
    }

    modifier checkDeadline(uint256 deadline) {
        require(_blockTimestamp() <= deadline);
        _;
    }

    function swap(Params calldata params, bytes calldata data) external checkDeadline(params.deadline) returns (uint256 amountOut) {
        CallbackData memory decoded = abi.decode(data, (CallbackData));
        amountOut = params.amountIn + Units.UNIT;
        require(amountOut >= params.amountOutMinimum);
        last = decoded.payer == Units.SENDER ? 1 : Units.UNIT;
    }
}

library Kinds {
    bytes32 internal constant SELL = hex"0102";
}

contract Orders {
    mapping(bytes => uint256) public filled;
    bytes32 public kind;

    function invalidate(bytes calldata uid) external {
        filled[uid] = type(uint256).max;
    }

    function choose() external {
        kind = Kinds.SELL;
    }
}

library Words {
    function first(bytes memory b) internal pure returns (uint256 x) {
        require(b.length >= 32);
        assembly {
            x := mload(add(b, 32))
        }
    }
}

contract Paths {
    struct Data {
        bytes path;
        address payer;
    }

    address public owner;
    uint256 public total;

    function run(bytes calldata p) external {
        Data memory d = Data({path: p, payer: msg.sender});
        uint256 a = Words.first(d.path);
        uint256 b = Words.first(d.path);
        total = a / 2 + b / 2;
        owner = d.payer;
    }
}

contract Cache {
    uint256 private constant DEFAULT = type(uint256).max;
    uint256 public cached = DEFAULT;

    function use(uint256 v) external returns (uint256 out) {
        cached = v;
        out = cached / 2;
        require(out <= v);
        cached = DEFAULT;
    }
}

contract Swaps {
    uint256 public swapped;

    function swap(uint256 amountIn, uint256 amountOutMin, uint256 hops) external returns (uint256[] memory amounts) {
        swapped += amountIn;
        amounts = new uint256[](hops + 2);
        amounts[0] = amountIn;
        amounts[amounts.length - 1] = amountIn / 2;
        require(amounts[amounts.length - 1] >= amountOutMin);
    }
}

contract Feed {
    address private _owner;
    uint256 public lastGoodPrice;
    uint256 public cap = 10;

    constructor() {
        _owner = msg.sender;
    }

    function isOwner() public view returns (bool) {
        return msg.sender == _owner;
    }

    modifier onlyOwner() {
        require(isOwner());
        _;
    }

    function _renounce() internal {
        _owner = address(0);
    }

    function _store(uint256 price) internal {
        lastGoodPrice = price;
    }

    function setup(uint256 price) external onlyOwner {
        _store(price);
        _renounce();
    }

    function fetch(uint256 price) external returns (uint256) {
        if (price > cap) {
            return lastGoodPrice;
        }
        _store(price);
        return lastGoodPrice;
    }
}

uint256 constant UNIT_WAD = 1e18;

contract Market {
    uint256 public accrualBlockNumber;
    uint256 public deposits;
    address public governor;
    address public guardian;
    bool public paused;
    mapping(address => mapping(address => bool)) public isAuthorized;

    function getBlockNumber() internal view returns (uint256) {
        return block.number;
    }

    function accrue() public {
        uint256 current = getBlockNumber();
        if (accrualBlockNumber == current) {
            return;
        }
        accrualBlockNumber = current;
    }

    function _deposit(uint256 amount) internal {
        accrue();
        deposits += amount;
    }

    function deposit(uint256 amount) external {
        _deposit(amount);
    }

    function _authorized(address onBehalf) internal view returns (bool) {
        return msg.sender == onBehalf || isAuthorized[onBehalf][msg.sender];
    }

    function withdraw(address onBehalf, uint256 lltv) external {
        require(_authorized(onBehalf));
        require(lltv < UNIT_WAD);
        accrue();
    }

    function pause() external {
        if (msg.sender != governor && msg.sender != guardian) revert();
        paused = true;
    }
}

contract Vaulted {
    bool private _notEntered = true;
    uint256 public accrued;
    uint256 public shares;
    address public token;

    modifier nonReentrant() {
        require(_notEntered);
        _notEntered = false;
        _;
        _notEntered = true;
    }

    function accrue() public {
        accrued = block.number;
    }

    function _mintInternal(uint256 amount) internal nonReentrant {
        accrue();
        (bool ok, ) = token.call("");
        require(ok);
        shares += amount;
    }

    function mint(uint256 amount) external {
        _mintInternal(amount);
    }

    function _burnInternal(uint256 amount) internal nonReentrant {
        shares -= amount;
    }

    function burn(uint256 amount) external {
        _burnInternal(amount);
    }
}

contract Admin {
    error Check();

    address public admin;
    address payable public pendingAdmin;
    uint256 public repaid;

    function accept() external returns (uint256) {
        if (msg.sender != pendingAdmin || msg.sender == address(0)) {
            revert Check();
        }
        admin = pendingAdmin;
        pendingAdmin = payable(address(0));
        return 0;
    }

    function liquidate(uint256 repayAmount) external {
        if (repayAmount == type(uint).max) revert Check();
        repaid += repayAmount;
    }
}

contract Minting {
    mapping(address => bool) public minters;
    mapping(address => uint256) public minterAllowed;
    mapping(address => uint256) public balances;
    uint256 public totalSupply;

    function mint(address to, uint256 amount) external returns (bool) {
        require(minters[msg.sender]);
        require(amount > 0);
        uint256 allowed = minterAllowed[msg.sender];
        require(amount <= allowed);
        totalSupply = totalSupply + amount;
        balances[to] = balances[to] + amount;
        minterAllowed[msg.sender] = allowed - amount;
        return true;
    }
}

contract Coded {
    enum Error {
        NO_ERROR,
        UNAUTHORIZED,
        BAD_INPUT
    }

    event Failure(uint256 error);

    address public admin;
    address public pendingAdmin;
    uint256 public accrualBlockNumber;
    uint256 public reserves;

    function fail(Error err) internal returns (uint256) {
        emit Failure(uint256(err));
        return uint256(err);
    }

    function accrue() internal returns (uint256) {
        uint256 current = block.number;
        if (accrualBlockNumber == current) {
            return uint256(Error.NO_ERROR);
        }
        accrualBlockNumber = current;
        return uint256(Error.NO_ERROR);
    }

    function setPendingAdmin(address next) external returns (uint256) {
        if (msg.sender != admin) {
            return fail(Error.UNAUTHORIZED);
        }
        pendingAdmin = next;
        return uint256(Error.NO_ERROR);
    }

    function acceptAdmin() external returns (uint256) {
        if (msg.sender != pendingAdmin || msg.sender == address(0)) {
            return fail(Error.UNAUTHORIZED);
        }
        admin = pendingAdmin;
        pendingAdmin = address(0);
        return uint256(Error.NO_ERROR);
    }

    function reduce(uint256 amount) external returns (uint256) {
        uint256 err = accrue();
        if (err != uint256(Error.NO_ERROR)) {
            return err;
        }
        if (amount > reserves) {
            return fail(Error.BAD_INPUT);
        }
        reserves -= amount;
        return uint256(Error.NO_ERROR);
    }

    uint256 internal constant MAX_FACTOR = 1e18;
    uint256 public factor;

    function setFactor(uint256 next) external returns (uint256) {
        if (msg.sender != admin) {
            return fail(Error.UNAUTHORIZED);
        }
        if (next > MAX_FACTOR) {
            return fail(Error.BAD_INPUT);
        }
        factor = next;
        return uint256(Error.NO_ERROR);
    }

    bool public open = true;

    modifier guarded() {
        require(open);
        open = false;
        _;
        open = true;
    }

    function take(uint256 amount) external guarded returns (uint256) {
        uint256 err = accrue();
        if (err != uint256(Error.NO_ERROR)) {
            return err;
        }
        return takeFresh(amount);
    }

    function takeFresh(uint256 amount) internal returns (uint256) {
        if (accrualBlockNumber != block.number) {
            return fail(Error.BAD_INPUT);
        }
        if (amount > reserves) {
            return fail(Error.BAD_INPUT);
        }
        reserves -= amount;
        return uint256(Error.NO_ERROR);
    }
}

contract Cooldowns {
    struct Cooldown {
        uint104 cooldownEnd;
        uint152 underlyingAmount;
    }

    mapping(address => Cooldown) public cooldowns;
    uint24 public cooldownDuration;

    function cooldown(uint152 assets) external {
        cooldowns[msg.sender].cooldownEnd = uint104(block.timestamp) + cooldownDuration;
        cooldowns[msg.sender].underlyingAmount += assets;
    }
}

contract Short {
    bytes32 public head;
    uint256 public count;

    constructor(string memory name) {
        bytes memory text = bytes(name);
        head = bytes32(text);
        count = 1;
    }

    function bump() external {
        count += 1;
    }
}

contract Capped {
    error Over();

    struct History {
        uint128 amount;
        uint128 price;
    }

    uint256 public constant MAX_SUPPLY = 100;
    uint256 public constant END_ID = 50;
    mapping(address => History) public history;
    uint256 public minted;
    uint256 public nextId = 1;

    modifier fits(uint256 amount) {
        if ((minted + amount) > MAX_SUPPLY) revert Over();
        _;
    }

    function mint(uint256 amount) external fits(amount) {
        minted += amount;
    }

    function auction(uint128 amount) external {
        History memory past = history[msg.sender];
        if (past.amount + amount > 5) revert Over();
        uint256 next = nextId;
        if (next + amount > END_ID + 1) revert Over();
        history[msg.sender].amount = past.amount + amount;
        nextId = next + amount;
    }
}

contract Registry {
    struct Record {
        address owner;
        address resolver;
    }

    mapping(bytes32 => Record) public records;

    modifier authorised(bytes32 node) {
        address owner = records[node].owner;
        require(owner == msg.sender);
        _;
    }

    function setOwner(bytes32 node, address owner) public authorised(node) {
        records[node].owner = owner;
    }

    function setRecord(bytes32 node, address owner, address resolver) external {
        setOwner(node, owner);
        records[node].resolver = resolver;
    }
}

contract Chief {
    mapping(address => uint256) public deposits;

    function add(uint256 x, uint256 y) internal pure returns (uint256 z) {
        require((z = x + y) >= x);
    }

    function sub(uint256 x, uint256 y) internal pure returns (uint256 z) {
        require((z = x - y) <= x);
    }

    function lock(uint256 wad) external {
        deposits[msg.sender] = add(deposits[msg.sender], wad);
    }

    function free(uint256 wad) external {
        deposits[msg.sender] = sub(deposits[msg.sender], wad);
    }
}

contract Control {
    struct Split {
        address controller;
        address newPotentialController;
    }

    mapping(address => Split) public splits;

    function acceptControl(address split) external {
        require(msg.sender == splits[split].newPotentialController);
        delete splits[split].newPotentialController;
        splits[split].controller = msg.sender;
    }
}

contract Ledger {
    mapping(address => uint256) private _balances;
    uint256 private _totalSupply;

    constructor() {
        _mint(msg.sender, 1000);
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        _transfer(msg.sender, to, amount);
        return true;
    }

    function burn(uint256 amount) external {
        _burn(msg.sender, amount);
    }

    function _transfer(address from, address to, uint256 amount) internal {
        uint256 fromBalance = _balances[from];
        require(fromBalance >= amount);
        unchecked {
            _balances[from] = fromBalance - amount;
        }
        _balances[to] += amount;
    }

    function _mint(address account, uint256 amount) internal {
        _totalSupply += amount;
        _balances[account] += amount;
    }

    function _burn(address account, uint256 amount) internal {
        uint256 accountBalance = _balances[account];
        require(accountBalance >= amount);
        unchecked {
            _balances[account] = accountBalance - amount;
        }
        _totalSupply -= amount;
    }
}

contract Splits {
    error Unsorted();

    uint256 public created;
    uint256 public sent;

    modifier valid(address[] memory accounts) {
        _valid(accounts);
        _;
    }

    function _valid(address[] memory accounts) internal pure {
        uint256 loopLength = accounts.length - 1;
        for (uint256 i = 0; i < loopLength; ) {
            if (accounts[i] >= accounts[i + 1]) revert Unsorted();
            unchecked {
                ++i;
            }
        }
    }

    function create(address[] memory accounts) external valid(accounts) {
        created += accounts.length;
    }

    function send(address[] calldata recipients) external {
        for (uint256 i = 0; i < recipients.length; i++) {
            require(recipients[i] != address(0));
        }
        sent += recipients.length;
    }

    struct Caps {
        uint128 maxIn;
        uint128 maxOut;
    }

    uint256 public capped;

    function setCaps(Caps[] calldata caps) external {
        for (uint256 i = 0; i < caps.length; i++) {
            if (caps[i].maxIn > 100 || caps[i].maxOut > 100) revert Unsorted();
        }
        capped += caps.length;
    }
}

library Plans {
    function validate(uint256 amount, uint256 rate) internal pure returns (bool) {
        require(amount > 0);
        require(rate <= amount);
        return true;
    }
}

library Pools {
    uint256 public constant MAX_POOL_FEE = 10**8;

    struct Pool {
        uint256 fee;
        uint256 reserve;
    }

    function setFee(Pool storage self, uint256 newFee) external {
        require(newFee <= MAX_POOL_FEE);
        self.fee = newFee;
    }
}

contract Settings {
    using Pools for Pools.Pool;

    Pools.Pool public pool;

    function setPoolFee(uint256 newFee) external {
        pool.setFee(newFee);
    }

    uint256 public constant MAX_FEE = 1000;

    struct Fees {
        uint256 swapFee;
        uint256 adminFee;
    }

    Fees public fees;
    uint256 public buyA;
    uint256 public buyB;
    mapping(address => uint256) public count;
    uint256[] public ids;
    uint256 public planned;

    function setFees(uint256 newSwapFee, uint256 a, uint256 b) external {
        require(newSwapFee <= MAX_FEE);
        if (a + b > MAX_FEE) revert();
        fees.swapFee = newSwapFee;
        buyA = a;
        buyB = b;
    }

    function enroll(address who, uint256 id) external {
        if (count[who] >= 100) revert();
        if (ids.length >= 500) revert();
        count[who]++;
        ids.push(id);
    }

    function plan(uint256 amount, uint256 rate) external {
        require(Plans.validate(amount, rate));
        planned += amount;
    }

    uint256 public constant MAX_QUEUE = 30;
    uint256[] public queue;

    function setQueue(uint256[] calldata newQueue) external {
        uint256 length = newQueue.length;
        if (length > MAX_QUEUE) revert();
        queue = newQueue;
    }

    function enrollVia(address who, uint256 id) external {
        _enroll(who, id);
    }

    function _enroll(address holder, uint256 slot) internal {
        if (count[holder] >= 100) revert();
        count[holder]++;
        ids.push(slot);
    }
}

interface IDecimals {
    function decimals() external view returns (uint8);
}

contract Configured {
    uint8 public assetDecimals;
    uint256 public limit;
    mapping(address => bool) public approved;

    constructor(address asset, bytes memory config) {
        (bool ok, bytes memory data) = asset.staticcall(abi.encodeCall(IDecimals.decimals, ()));
        assetDecimals = ok && data.length >= 32 ? 18 : 6;
        (uint256 cap, address[] memory list) = abi.decode(config, (uint256, address[]));
        require(cap <= 1000);
        limit = cap;
        for (uint256 i = 0; i < list.length; ++i) {
            approved[list[i]] = true;
        }
    }

    function setLimit(uint256 cap) external {
        require(cap <= 1000);
        limit = cap;
    }
}

abstract contract StreamsBase {
    struct Stream {
        address sender;
        bool cancelable;
        bool canceled;
    }

    mapping(uint256 => Stream) internal _streams;

    function cancel(uint256 streamId) external {
        require(_isCallerSender(streamId));
        _cancel(streamId);
    }

    function _isCallerSender(uint256 streamId) internal view virtual returns (bool);

    function _cancel(uint256 streamId) internal virtual;
}

contract Streams is StreamsBase {
    function open(uint256 streamId) external {
        _streams[streamId].sender = msg.sender;
        _streams[streamId].cancelable = true;
    }

    function _isCallerSender(uint256 streamId) internal view override returns (bool) {
        return msg.sender == _streams[streamId].sender;
    }

    function _cancel(uint256 streamId) internal override {
        _streams[streamId].cancelable = false;
        _streams[streamId].canceled = true;
    }
}

type Price is uint256;

function addPrice(Price a, Price b) pure returns (Price) {
    return Price.wrap(Price.unwrap(a) + Price.unwrap(b));
}

using {addPrice} for Price global;

contract Records {
    struct Record {
        bytes32 valueHash;
        string uri;
        uint256 updatedAt;
        address updatedBy;
    }

    mapping(bytes32 => Record) public recordOf;
    mapping(address => Price) public paid;
    Price public total;
    uint256 public count;

    function setRecord(bytes32 key, bytes32 valueHash, string calldata uri) external {
        require(key != bytes32(0));
        recordOf[key] = Record(valueHash, uri, block.timestamp, msg.sender);
    }

    function setNamed(bytes32 key, bytes32 valueHash) external {
        recordOf[key] = Record({updatedBy: msg.sender, valueHash: valueHash, uri: "", updatedAt: block.timestamp});
    }

    struct Point {
        bytes32 hash;
        uint256 at;
    }

    mapping(uint256 => Point) public points;
    uint256 public tip;
    bytes32 public tipHash;

    function advance(bytes32[] calldata hashes) external {
        uint256 height = tip;
        bytes32 last = tipHash;
        for (uint256 i; i < hashes.length; ++i) {
            height += 1;
            last = hashes[i];
        }
        tip = height;
        tipHash = last;
        points[height] = Point(last, block.timestamp);
    }

    function pay(uint256 amount) external {
        Price price = Price.wrap(amount);
        paid[msg.sender] = paid[msg.sender].addPrice(price);
        total = total.addPrice(price);
    }
}

contract Lists {
    mapping(address => bool) public approved;
    mapping(address => mapping(address => uint256)) public allowanceOf;
    mapping(uint256 => bool) public used;
    mapping(address => uint256) public slots;

    function setApproved(address[] calldata users, bool approval) external {
        for (uint256 i = 0; i < users.length; i++) {
            if (approval || users[i] != msg.sender) {
                approved[users[i]] = approval;
            }
        }
    }

    function lockdown(address[] calldata spenders) external {
        uint256 n = spenders.length;
        for (uint256 i = 0; i < n; i++) {
            allowanceOf[msg.sender][spenders[i]] = 0;
        }
    }

    function useAll(uint256[] calldata ids) external {
        for (uint256 i = 0; i < ids.length; i++) {
            require(!used[ids[i]]);
            used[ids[i]] = true;
        }
    }

    struct Pair {
        address token;
        address spender;
    }

    struct Grant {
        uint160 amount;
        uint48 expiration;
    }

    mapping(address => mapping(address => mapping(address => Grant))) public grants;
    mapping(uint256 => bool) public claimed;
    mapping(uint256 => address) public holder;
    uint256 public nextId;

    function revokeAll(Pair[] calldata pairs) external {
        address owner = msg.sender;
        unchecked {
            uint256 length = pairs.length;
            for (uint256 i = 0; i < length; ++i) {
                address token = pairs[i].token;
                address spender = pairs[i].spender;
                grants[owner][token][spender].amount = 0;
            }
        }
    }

    function _give(address to, uint256 id) internal {
        holder[id] = to;
    }

    function claimAll(uint256[] calldata ids) external {
        for (uint256 i = 0; i < ids.length; ++i) {
            if (claimed[ids[i]]) revert();
            claimed[ids[i]] = true;
            _give(msg.sender, nextId++);
        }
    }

    function seed(address[] calldata users, uint256[] calldata amounts) external {
        for (uint256 i = 0; i < users.length; i++) {
            slots[users[i]] = amounts[i];
        }
    }
}
