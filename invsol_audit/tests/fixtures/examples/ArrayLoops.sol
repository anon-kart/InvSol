// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract ArrayLoops {
    uint256[][] public grid;
    uint256[] public numbers;

    function addRow(uint256[] calldata row) external {
        grid.push(row);
    }

    function bump(uint256 scale) external {
        for (uint256 r = 0; r < grid.length; r++) {
            uint256[] storage row = grid[r];
            for (uint256 c = 0; c < row.length; c++) {
                grid[r][c] = row[c] + scale;
            }
        }
    }

    function reset(uint256 n) external {
        delete numbers;
        numbers = new uint256[](n);
    }

    function firstAbove(uint256 x) external view returns (int256 idx) {
        idx = -1;
        for (uint256 i = 0; i < numbers.length; i++) {
            if (numbers[i] > x) {
                idx = int256(i);
                break;
            }
        }
    }
}
