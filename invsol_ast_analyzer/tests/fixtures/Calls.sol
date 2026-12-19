pragma solidity ^0.8.20;
contract Calls {
    uint256 public total;
    function f(address[] memory a) public {
        for (uint i = 0; i < a.length; i++) {
            payable(a[i]).transfer(1);
            if (i > 2) { (bool ok, ) = a[i].call(""); require(ok); }
            if (i > 5) payable(a[i]).transfer(2);
            total += Calls(a[i]).total();
        }
    }
}
