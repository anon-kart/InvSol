pragma solidity ^0.4.24;

contract Legacy {
    enum Stage { Open, Closed }

    struct Holder {
        uint256 amount;
        uint256 unlock;
    }

    address public owner;
    uint256 public last;
    uint256 public oldHash;
    uint256[] public codes;
    Stage public stage;
    mapping(address => Holder) public holders;
    mapping(address => uint256) public balances;

    function Legacy() public {
        owner = msg.sender;
    }

    function guarded(uint256 x) public {
        if (x == 0) throw;
        last = x;
    }

    function digest(uint256 x) public {
        last = uint256(sha3(x));
    }

    function stale(uint256 n) public {
        require(n < block.number && block.number - n > 256);
        oldHash = uint256(block.blockhash(n));
    }

    function remember(uint256 a) public {
        var h = holders[msg.sender];
        h.amount = a;
    }

    function pop() public {
        codes.length--;
    }

    function clear() public {
        codes.length = 0;
    }

    function close() public {
        stage = Stage.Closed;
    }

    function withdraw(uint256 amount) public {
        require(balances[msg.sender] >= amount);
        if (msg.sender.call.value(amount)()) {
            balances[msg.sender] -= amount;
        }
    }

    function ping(address target) public returns (bool) {
        (bool ok, ) = target.call.gas(5000).value(0)("");
        return ok;
    }

    function sweep() public {
        require(msg.sender == owner);
        owner.transfer(this.balance);
    }

    function gasLeft() public view returns (uint256 r) {
        assembly {
            r := gas
        }
    }

    function poke() public {
        assembly {
            sstore(0, 1)
        }
    }

    function bump(uint256 x) public {
        last += x;
    }

    function fire(address target) public {
        target.call.value(0)();
        last = 2;
    }

    function refundAll(address[] payees) public {
        for (uint256 i = 0; i < payees.length; i++) {
            payees[i].send(1);
        }
    }

    function kill() public {
        require(msg.sender == owner);
        selfdestruct(owner);
    }
}
