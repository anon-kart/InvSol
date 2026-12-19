pragma solidity ^0.4.24;

contract Forwarder {
    address public owner;

    constructor() public {
        owner = msg.sender;
    }

    function transferOwner(address next) public {
        require(msg.sender == owner);
        owner = next;
    }

    function forward(address target, bytes data) public payable {
        target.call.value(msg.value)(data);
    }
}

contract Claimable is Forwarder {
    function claim() public {
        owner = msg.sender;
    }
}
