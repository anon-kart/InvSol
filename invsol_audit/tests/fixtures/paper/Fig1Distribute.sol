// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract Fig1Distribute {
    address[] public payees;
    mapping(address => uint256) public shares;
    uint256 public totalShares;

    function addPayee(address payee, uint256 share) public {
        require(payee != address(0));
        require(shares[payee] == 0);
        require(share > 0);
        require(totalShares + share <= 100);
        payees.push(payee);
        shares[payee] = share;
        totalShares += share;
    }

    receive() external payable {}

    function distribute() public {
        uint256 initBal = address(this).balance;
        uint256 sumShares = 0;
        for (uint i = 0; i < payees.length; i++) {
            sumShares += shares[payees[i]];
            uint256 payment = initBal * shares[payees[i]] / 100;
            payable(payees[i]).transfer(payment);
        }
    }
}
