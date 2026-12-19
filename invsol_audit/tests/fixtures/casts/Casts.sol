pragma solidity 0.5.16;

contract Pair {
    uint112 public reserve0;
    uint256 public locked;

    function update(uint256 balance0) external {
        require(balance0 <= uint112(-1));
        reserve0 = uint112(balance0);
    }

    function stuck(uint256 a) external {
        require(a > 10);
        require(a < 5);
        locked = a;
    }
}
