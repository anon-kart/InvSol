// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

abstract contract Pausable {
    bool private _paused;

    function paused() public view returns (bool) {
        return _paused;
    }

    modifier whenNotPaused() {
        require(!paused());
        _;
    }
}

contract Leading is Pausable {
    uint256 private status = 1;
    uint256 public total;
    address public owner;

    modifier nonReentrant() {
        require(status != 2);
        status = 2;
        _;
        status = 1;
    }

    modifier deadlineCheck(uint256 deadline) {
        require(block.timestamp <= deadline);
        _;
    }

    function _checkOwner() internal view {
        require(msg.sender == owner);
    }

    function swap(uint256 dx, uint256 minDy, uint256 deadline)
        external
        nonReentrant
        whenNotPaused
        deadlineCheck(deadline)
        returns (uint256 dy)
    {
        _checkOwner();
        require(dx > 0);
        total += dx;
        require(total <= 1000);
        dy = dx;
        if (dy < minDy) revert();
        require(minDy <= dx);
        for (uint256 i = 0; i < dx; i++) {
            dy += 1;
        }
        require(dy >= dx);
    }
}

library Cast {
    function small(uint256 x) internal pure returns (uint128 y) {
        y = uint128(x);
        require(y == x);
    }
}

contract Pool {
    using Cast for uint256;

    struct Slot {
        uint160 price;
        bool open;
    }

    struct Params {
        address owner;
        int24 lo;
        int24 hi;
        uint128 amount;
    }

    Slot public slot;
    mapping(bytes32 => uint128) public positions;
    uint256 public calls;

    function _ticks(int24 lo, int24 hi) private pure {
        require(lo < hi);
        require(lo >= -100);
    }

    function _modify(Params memory params) private returns (uint128) {
        _ticks(params.lo, params.hi);
        bytes32 key = keccak256(abi.encodePacked(params.owner, params.lo, params.hi));
        positions[key] += params.amount;
        return positions[key];
    }

    function mint(int24 lo, int24 hi, uint256 amount) external returns (uint128 added) {
        Slot memory start = slot;
        require(start.open);
        slot.open = false;
        require(start.price > 0);
        added = _modify(Params({owner: msg.sender, lo: lo, hi: hi, amount: amount.small()}));
        slot.open = true;
    }

    function burn(int24 lo, int24 hi) external {
        require(slot.open);
        _ticks(lo, hi);
        for (uint256 i = 0; i < 2; i++) {
            calls += 1;
        }
        _ticks(hi, lo);
    }

    bool public started;

    function _fresh() private view returns (bool) {
        uint256 size;
        address self = address(this);
        assembly {
            size := extcodesize(self)
        }
        return size == 0;
    }

    function _stored() private view returns (bool flag) {
        assembly {
            flag := sload(0)
        }
    }

    function start() external {
        require(_fresh() || !started);
        started = true;
        require(_stored() || calls == 0);
    }

    function reprice(uint160 price) external {
        slot.price = price;
        Slot memory current = slot;
        require(current.price > 0);
    }
}
