pragma solidity ^0.4.24;

contract Bank {
    mapping(address => uint256) balances;

    function deposit() public payable {
        balances[msg.sender] += msg.value;
    }

    function withdraw(uint256 amount) public {
        require(amount <= balances[msg.sender]);
        balances[msg.sender] -= amount;
        msg.sender.transfer(amount);
    }
}

contract Refunder {
    mapping(address => uint256) balances;

    function deposit() public payable {
        balances[msg.sender] += msg.value;
    }

    function refund() public {
        msg.sender.transfer(balances[msg.sender]);
    }
}

contract Reentrant {
    mapping(address => uint256) credit;

    function donate() public payable {
        credit[msg.sender] += msg.value;
    }

    function withdraw(uint256 amount) public {
        require(amount <= credit[msg.sender]);
        require(msg.sender.call.value(amount)());
        credit[msg.sender] -= amount;
    }
}

contract Log {
    function note(uint256 value) public {}
}

contract Logged {
    mapping(address => uint256) balances;
    Log log;

    constructor() public {
        log = new Log();
    }

    function deposit() public payable {
        balances[msg.sender] += msg.value;
        log.note(msg.value);
    }
}

contract AirDrop {
    function transfer(address token, address[] tos, uint256 v, uint256 decimals) public returns (bool) {
        bytes4 id = bytes4(keccak256("transferFrom(address,address,uint256)"));
        uint256 value = v * 10 ** decimals;
        for (uint256 i = 0; i < tos.length; i++) {
            token.call(id, msg.sender, tos[i], value);
        }
        return true;
    }
}
