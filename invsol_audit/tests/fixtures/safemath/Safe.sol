// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

library SafeMath {
    function add(uint256 a, uint256 b) internal pure returns (uint256) {
        uint256 c = a + b;
        require(c >= a, "SafeMath: addition overflow");
        return c;
    }

    function sub(uint256 a, uint256 b) internal pure returns (uint256) {
        return sub(a, b, "SafeMath: subtraction overflow");
    }

    function sub(uint256 a, uint256 b, string memory errorMessage) internal pure returns (uint256) {
        require(b <= a, errorMessage);
        uint256 c = a - b;
        return c;
    }

    function mul(uint256 a, uint256 b) internal pure returns (uint256) {
        if (a == 0) {
            return 0;
        }
        uint256 c = a * b;
        require(c / a == b, "SafeMath: multiplication overflow");
        return c;
    }

    function div(uint256 a, uint256 b) internal pure returns (uint256) {
        require(b > 0, "SafeMath: division by zero");
        uint256 c = a / b;
        return c;
    }

    function mod(uint256 a, uint256 b) internal pure returns (uint256) {
        require(b != 0, "SafeMath: modulo by zero");
        return a % b;
    }

    function loose(uint256 a, uint256 b) internal pure returns (uint256) {
        return a + b;
    }
}

contract Staking {
    using SafeMath for uint256;

    uint256 public total;
    uint256 public rate;
    mapping(address => uint256) public balances;

    function stake(uint256 amount) external {
        total = total.add(amount);
        balances[msg.sender] = balances[msg.sender].add(amount);
    }

    function unstake(uint256 amount) external {
        balances[msg.sender] = balances[msg.sender].sub(amount);
        total = total.sub(amount);
    }

    function setRate(uint256 reward, uint256 duration) external {
        rate = reward.mul(1e18).div(duration);
    }
}
