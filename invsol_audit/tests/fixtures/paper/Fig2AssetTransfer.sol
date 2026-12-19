// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract Fig2AssetTransfer {
    address public owner;

    constructor() {
        owner = msg.sender;
    }

    function transferOwnership(address newOwner) public {
        require(msg.sender == owner, "Only the owner can transfer ownership.");
        owner = newOwner;
    }
}
