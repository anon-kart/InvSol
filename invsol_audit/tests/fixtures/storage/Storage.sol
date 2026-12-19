pragma solidity ^0.4.24;

contract Forwarder {
    address owner;

    constructor() public {
        owner = msg.sender;
    }

    function forward(address callee, bytes data) public {
        require(callee.delegatecall(data));
    }
}

contract Caller {
    address owner;
    uint count;

    constructor() public {
        owner = msg.sender;
    }

    function bump(address to) public {
        count++;
        to.call.value(0)();
    }
}

contract Grow {
    address public owner;
    uint256[] map;

    function set(uint256 key, uint256 value) public {
        if (map.length <= key) {
            map.length = key + 1;
        }
        map[key] = value;
    }
}

contract Bounded {
    address public owner;
    uint256[] map;

    constructor() public {
        owner = msg.sender;
    }

    function put(uint256 key, uint256 value) public {
        require(key < map.length);
        map[key] = value;
    }

    function add(uint256 value) public {
        map.push(value);
    }
}

contract Doomed {
    function end() public {
        selfdestruct(msg.sender);
    }
}

contract Guarded {
    address owner;

    constructor() public {
        owner = msg.sender;
    }

    function end() public {
        if (msg.sender == owner) selfdestruct(owner);
    }
}
