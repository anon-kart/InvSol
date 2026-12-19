pragma solidity ^0.4.24;

contract Auction {
    address leader;
    uint best;

    function bid() public payable {
        require(msg.value > best);
        if (leader != 0) {
            require(leader.send(best));
        }
        leader = msg.sender;
        best = msg.value;
    }
}

contract PullAuction {
    address leader;
    uint best;
    mapping(address => uint) owed;

    function bid() public payable {
        require(msg.value > best);
        if (leader != 0 && !leader.send(best)) {
            owed[leader] += best;
        }
        leader = msg.sender;
        best = msg.value;
    }
}

contract Refunds {
    address[] payees;
    mapping(address => uint) due;

    function join() public payable {
        payees.push(msg.sender);
        due[msg.sender] += msg.value;
    }

    function refundAll() public {
        for (uint i = 0; i < payees.length; i++) {
            payees[i].transfer(due[payees[i]]);
        }
    }
}

contract Owned {
    address owner;
    uint fee;

    constructor() public {
        owner = msg.sender;
    }

    function claim() public {
        require(msg.sender == owner);
        owner = msg.sender;
    }

    function pay() public payable {
        owner.transfer(msg.value);
    }

    function withdraw() public {
        msg.sender.transfer(address(this).balance);
    }
}
