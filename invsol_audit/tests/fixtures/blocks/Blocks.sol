pragma solidity ^0.4.24;

contract Wheel {
    uint lastSpin;

    function spin() public payable {
        require(msg.value == 1 ether);
        require(now != lastSpin);
        lastSpin = now;
        if (now % 15 == 0) {
            msg.sender.transfer(address(this).balance);
        }
    }
}

contract Vault {
    mapping(address => uint) owed;
    mapping(address => uint) unlock;

    function deposit() public payable {
        owed[msg.sender] += msg.value;
        unlock[msg.sender] = now + 1 weeks;
    }

    function withdraw() public {
        require(now > unlock[msg.sender]);
        uint amount = owed[msg.sender];
        owed[msg.sender] = 0;
        msg.sender.transfer(amount);
    }
}

contract Coin {
    function flip() public payable {
        require(msg.value == 1 ether);
        if (uint(blockhash(block.number - 1)) % 2 == 0) {
            msg.sender.transfer(2 ether);
        }
    }
}

contract Bounty {
    address owner;
    uint reward;
    bool claimed;

    constructor() public {
        owner = msg.sender;
    }

    function setReward() public payable {
        require(msg.sender == owner);
        require(!claimed);
        owner.transfer(reward);
        reward = msg.value;
    }

    function claim(uint answer) public {
        require(!claimed);
        require(answer < 10);
        msg.sender.transfer(reward);
        claimed = true;
    }
}
