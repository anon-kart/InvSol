// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

contract Pointers {
    struct Position {
        uint256 amount;
    }

    mapping(uint256 => Position) public positions;
    address public owner;

    constructor() {
        owner = msg.sender;
    }

    function clear(uint256 id) external {
        Position storage p = positions[id];
        p.amount = 0;
    }

    function clearThroughHelper(uint256 id) external {
        _position(id).amount = 0;
    }

    function _position(uint256 id) internal view returns (Position storage) {
        return positions[id];
    }

    function poke(address target) external {
        (bool ok, ) = target.call("");
        require(ok);
    }
}

contract Frame {
    uint256 public total;
    uint256 public cap = 100;
    uint256 public marks;

    function add(uint256 x) external {
        require(total + x <= cap);
        total += x;
    }

    function twice(uint256 x) internal pure returns (uint256) {
        return 2 * x;
    }

    function mark(uint256 x) external {
        function(uint256) internal pure returns (uint256) f = twice;
        marks = f(x);
    }
}

contract FrameWrites {
    uint256 public total;
    uint256 public cap = 100;

    function add(uint256 x) external {
        require(total + x <= cap);
        total += x;
    }

    function twice(uint256 x) internal pure returns (uint256) {
        return 2 * x;
    }

    function reset(uint256 x) external {
        function(uint256) internal pure returns (uint256) f = twice;
        total = f(x);
    }
}
