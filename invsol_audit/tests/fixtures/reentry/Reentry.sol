pragma solidity ^0.4.24;

contract Reentry {
    mapping (address => uint) public balances;
    uint public limit;

    function setLimit(uint value) public {
        limit = value;
    }

    function deposit() public payable {
        balances[msg.sender] += msg.value;
    }

    function withdraw(uint amount) public {
        if (balances[msg.sender] >= amount) {
            if (msg.sender.call.value(amount)()) {
                balances[msg.sender] -= amount;
            }
        }
    }

    function withdrawFirst(uint amount) public {
        if (balances[msg.sender] >= amount) {
            balances[msg.sender] -= amount;
            require(msg.sender.call.value(amount)());
        }
    }
}
