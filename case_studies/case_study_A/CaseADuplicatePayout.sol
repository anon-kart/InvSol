// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract CaseADuplicatePayout {
    receive() external payable {}

    function distribute(address[] memory recipients, uint amount) public {
        for (uint i = 0; i < recipients.length; i++) {
            payable(recipients[i]).transfer(amount);
        }
    }
}
