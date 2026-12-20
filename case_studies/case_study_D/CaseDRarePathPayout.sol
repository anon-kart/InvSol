// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract CaseDRarePathPayout {
    mapping(address => uint256) public share;
    address[] public payees;
    bool public active;

    function addPayee(address payee, uint256 amount) external {
        payees.push(payee);
        share[payee] = amount;
    }

    receive() external payable {}

    function setActive(bytes32 salt) external {
        require(uint256(keccak256(abi.encode(salt))) % 10_000 == 7);
        active = true;
    }

    function distribute() external {
        require(active);
        uint256 total = 0;
        uint256 bal0 = address(this).balance;
        for (uint256 i = 0; i < payees.length; i++) {
            total += share[payees[i]];
            require(total <= bal0);
            payable(payees[i]).transfer(share[payees[i]]);
        }
    }
}
