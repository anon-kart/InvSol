// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

contract Timed {
    error Early();

    address public owner;
    uint256 public expiresAt;

    constructor() {
        owner = msg.sender;
        expiresAt = block.timestamp + 1 days;
    }

    function _checkOwner() internal view {
        require(owner == msg.sender);
    }

    modifier onlyOwner() {
        _checkOwner();
        _;
    }

    function claim() external onlyOwner {
        if (block.timestamp <= expiresAt) revert Early();
        expiresAt = 0;
    }
}

contract Merge {
    struct Bid {
        uint256 placed;
    }

    mapping(uint256 => Bid) public bids;
    uint256 public total;

    function bid(uint256 index, uint256 amount) external {
        Bid memory mine;
        if (index > 0) {
            mine = bids[index];
        }
        mine.placed += amount;
        bids[index] = mine;
        total += amount;
    }
}

contract Registry {
    address[] public members;
    mapping(address => bool) public isMember;
    uint256 public quorum;

    constructor() {
        members.push(msg.sender);
        isMember[msg.sender] = true;
        quorum = 1;
    }

    function add(address who) external {
        require(isMember[msg.sender]);
        require(!isMember[who]);
        isMember[who] = true;
        members.push(who);
    }
}

contract Owners {
    address[] public owners;
    mapping(address => bool) public isOwner;

    constructor() {
        owners.push(msg.sender);
        isOwner[msg.sender] = true;
    }

    function add(address who) external {
        require(isOwner[msg.sender]);
        require(!isOwner[who]);
        isOwner[who] = true;
        owners.push(who);
    }

    function remove(address who) external {
        require(isOwner[msg.sender]);
        require(isOwner[who]);
        require(who != msg.sender);
        isOwner[who] = false;
        for (uint256 i = 0; i < owners.length; i++) {
            if (owners[i] == who) {
                owners[i] = owners[owners.length - 1];
                owners.pop();
                break;
            }
        }
    }
}

contract Auction {
    struct Ticket {
        uint256 approvals;
    }

    uint256 public totalBids;
    uint256 public totalForAuction = 100;
    Ticket[] public tickets;

    function bid(uint256 amount) external {
        uint256 next = totalBids + amount;
        if (next > totalForAuction) revert();
        totalBids = next;
    }

    function open() external {
        tickets.push(Ticket(0));
    }

    function approve(uint256 index) external {
        Ticket storage ticket = tickets[index];
        ticket.approvals += 1;
    }
}

contract Refunds {
    uint256 public progress;
    uint256 public count;
    address[] public payees;

    function join() external {
        payees.push(msg.sender);
        count += 1;
    }

    function refund() external {
        uint256 start = progress;
        for (uint256 i = start; i < count; i++) {
            (bool ok, ) = payees[i].call{value: 1}("");
            require(ok);
        }
        progress = count;
    }
}

contract RoleBase {
    error Unauthorized();

    mapping(bytes32 => mapping(address => bool)) internal roles;

    function hasRole(bytes32 role, address account) public view returns (bool) {
        return roles[role][account];
    }

    function _checkRole(bytes32 role) internal view {
        _checkRole(role, msg.sender);
    }

    function _checkRole(bytes32 role, address account) internal view {
        if (!hasRole(role, account)) revert Unauthorized();
    }

    modifier onlyRole(bytes32 role) {
        _checkRole(role);
        _;
    }
}

contract Named {
    string internal label;

    constructor(string memory name) {
        require(bytes(name).length > 0);
        label = name;
    }
}

contract Permitted is Named {
    constructor(string memory name) Named(name) {}
}

contract Minter is RoleBase, Permitted {
    bytes32 public constant MINTER = bytes32(uint256(1));

    uint256 public supply;
    uint256 public cap;

    constructor(uint256 limit) Permitted("Coin") {
        require(limit > 0);
        cap = limit;
        roles[MINTER][msg.sender] = true;
    }

    function mint(uint256 amount) external onlyRole(MINTER) {
        require(supply + amount <= cap);
        supply += amount;
    }
}

contract Pauser is RoleBase {
    bytes32 public constant PAUSER = keccak256("PAUSER");

    bool public stopped;

    constructor() {
        roles[PAUSER][msg.sender] = true;
    }

    function pause() external onlyRole(PAUSER) {
        stopped = true;
    }
}

contract Deposits {
    struct Deposit {
        uint256 endTime;
        bool withdrawn;
        uint256 amount;
    }

    mapping(address => Deposit[]) internal deposits;

    function add(uint256 endTime) external payable {
        deposits[msg.sender].push(Deposit(endTime, false, msg.value));
    }

    function withdraw(uint256 id) external {
        Deposit storage d = deposits[msg.sender][id];
        require(!d.withdrawn);
        require(block.timestamp >= d.endTime);
        d.withdrawn = true;
        payable(msg.sender).transfer(d.amount);
    }
}

contract Ledger {
    uint256 public supply;
    mapping(address => uint256) public balance;

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }

    function _mint(address to, uint256 amount) internal {
        supply += amount;
        balance[to] += amount;
    }
}

interface IOracle {
    function price() external view returns (uint256);
}

contract Feed {
    IOracle public oracle;
    uint256 public lastGood;
    uint256 public failures;

    constructor(IOracle source) {
        oracle = source;
        lastGood = 1;
    }

    function update() external {
        try oracle.price() returns (uint256 p) {
            if (p > 0) {
                lastGood = p;
            }
        } catch {
            failures += 1;
        }
    }
}

contract Tokens {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    function transfer(address to, uint256 amount) external {
        _move(msg.sender, to, amount);
    }

    function transferFrom(address from, address to, uint256 amount) external {
        require(allowance[from][msg.sender] >= amount);
        allowance[from][msg.sender] -= amount;
        _move(from, to, amount);
    }

    function _move(address from, address to, uint256 amount) internal {
        require(balanceOf[from] >= amount);
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
    }
}
