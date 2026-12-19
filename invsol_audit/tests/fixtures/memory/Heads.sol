// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

contract LoopBeforeWrite {
    uint256 public total;
    uint256 public cap = 1000;
    uint256[] public items;

    function push(uint256 v) external {
        items.push(v);
    }

    function addAll(uint256 x) external {
        uint256 n;
        for (uint256 i = 0; i < items.length; i++) {
            n += items[i];
        }
        require(total + x + n <= cap);
        total += x + n;
    }
}

contract LoopAfterWrite {
    uint256 public total;
    uint256 public cap = 1000;
    uint256[] public items;

    function push(uint256 v) external {
        items.push(v);
    }

    function addThenCount(uint256 x) external returns (uint256 n) {
        require(total + x <= cap);
        total += x;
        for (uint256 i = 0; i < items.length; i++) {
            if (items[i] <= total) {
                n++;
            }
        }
    }
}
