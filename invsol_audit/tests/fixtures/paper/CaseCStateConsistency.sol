// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract CaseCStateConsistency {
    uint256 public balance;

    function update(uint256 amount) public {
        require(amount > 0);
        balance += amount;
    }
}
