// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract PaperToken {
    mapping(address => uint256) public balanceOf;

    constructor(uint256 supply) {
        balanceOf[msg.sender] = supply;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        require(balanceOf[msg.sender] >= amount);
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

contract CaseBPrefixSumGuarded {
    PaperToken public token;

    constructor() {
        token = new PaperToken(1_000_000);
    }

    function distribute(address[] memory payees, uint[] memory shares) public {
        require(payees.length == shares.length);
        uint total = 0;
        uint balanceBefore = token.balanceOf(address(this));
        for (uint i = 0; i < payees.length; i++) {
            total += shares[i];
            require(total <= balanceBefore);
            token.transfer(payees[i], shares[i]);
        }
    }
}
