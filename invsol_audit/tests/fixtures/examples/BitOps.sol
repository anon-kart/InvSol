// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract BitOps {
    uint8 public counter;
    int8 public level;
    uint256 public flags;

    function tick() external {
        unchecked {
            counter += 1;
        }
    }

    function lower(int8 d) external {
        level -= d;
    }

    function clearLow() external {
        flags = flags & ~uint256(0xff);
    }

    function setFlag(uint256 bit) external {
        require(bit < 256);
        flags = flags | (uint256(1) << bit);
    }
}
