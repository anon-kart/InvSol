pragma solidity ^0.4.24;

contract Wrap {
    uint public count = 1;
    mapping (address => uint) public balances;

    function run(uint input) public {
        count += input;
    }

    function safeRun(uint input) public {
        uint next = count + input;
        assert(next >= count);
        count = next;
    }

    function deposit() public payable {
        balances[msg.sender] += msg.value;
    }

    function transfer(address to, uint value) public {
        require(balances[msg.sender] >= value);
        balances[msg.sender] -= value;
        balances[to] += value;
    }
}
