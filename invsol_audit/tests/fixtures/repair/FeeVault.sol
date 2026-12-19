// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract FeeVault {
    address public owner;
    uint256 public freeLimit;
    uint256 public feesCollected;
    uint256 public totalDeposits;
    mapping(address => uint256) public balances;

    constructor() {
        owner = msg.sender;
        freeLimit = 1000 ether;
    }

    function setFreeLimit(uint256 newLimit) external {
        require(msg.sender == owner, "owner");
        freeLimit = newLimit;
    }

    function deposit() external payable {
        balances[msg.sender] += msg.value;
        totalDeposits += msg.value;
    }

    function withdraw(uint256 amount) external {
        require(balances[msg.sender] >= amount, "balance");
        uint256 fee = 0;
        if (amount > freeLimit) {
            fee = amount / 100;
        }
        balances[msg.sender] -= amount;
        totalDeposits -= amount;
        feesCollected += fee;
        payable(msg.sender).transfer(amount - fee);
    }
}
