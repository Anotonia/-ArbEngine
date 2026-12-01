#include "engine.hpp"
#include <iostream>
#include <sstream>
using namespace arb;
#define CHECK(x) if(!(x))throw std::runtime_error(#x)
template<class F> void rejects(F f){bool yes=false;try{f();}catch(const std::exception&){yes=true;}CHECK(yes);}
int main(int argc, char** argv) {
 if (argc == 2 && std::string_view(argv[1]) == "--quote-stream") {
  std::string input, reserve_in, reserve_out;
  U fee;
  while (std::cin >> input >> reserve_in >> reserve_out >> fee) {
   std::cout << to_decimal(quote(parse_amount(input), parse_amount(reserve_in), parse_amount(reserve_out), fee)) << '\n';
  }
  return std::cin.eof() ? 0 : 1;
 }
 if (argc != 1) return 1;
 int passed=0;auto test=[&](const char* n,auto f){try{f();++passed;std::cout<<"PASS "<<n<<'\n';}catch(const std::exception& e){std::cerr<<"FAIL "<<n<<": "<<e.what()<<'\n';std::exit(1);}};I t=1000;
 test("known quote",[]{CHECK(quote(1000,10000,10000,30)==906);});
 test("full uint64 exactness",[]{U m=~U(0);CHECK(quote(1,1,m,0)==m/2);CHECK(quote(m,m,m,0)==m/2);});
 test("uint112 reserves and uint128 amount bounds",[]{
  CHECK(quote(max_pool_reserve,max_pool_reserve,max_pool_reserve,0)==max_pool_reserve/2);
  CHECK(quote(max_amount,max_amount,max_amount,0)==max_amount/2);
  CHECK(parse_amount(to_decimal(max_amount))==max_amount);
  rejects([]{parse_amount("340282366920938463463374607431768211456");});
  rejects([]{parse_amount("-1");});
 });
 test("discovery incremental",[&]{Engine e(fixture(3));auto r=e.apply({1,t,false,{{"p0-a",100000000,100000000}}},t);CHECK(r.best&&r.best->net>0&&r.evaluated<e.routes().size());});
 test("gap and sticky halt",[&]{Engine e(fixture(2));rejects([&]{e.apply({2,t,false,{{"p0-a",1,1}}},t);});CHECK(e.halted());rejects([&]{e.apply({1,t,false,{{"p0-a",1,1}}},t);});});
 test("atomic invalid batch",[&]{Engine e(fixture(2));auto old=e.pools()[0].ra;rejects([&]{e.apply({1,t,false,{{"p0-a",1,1},{"bad",1,1}}},t);});CHECK(e.pools()[0].ra==old);});
 test("duplicate pool update",[&]{Engine e(fixture(2));rejects([&]{e.apply({1,t,false,{{"p0-a",1,1},{"p0-a",2,2}}},t);});});
 test("stale future reorg",[&]{for(auto ev:std::vector<Event>{{1,0,false,{{"p0-a",1,1}}},{1,t+1,false,{{"p0-a",1,1}}},{1,t,true,{{"p0-a",1,1}}}}){Engine e(fixture(2));rejects([&]{e.apply(ev,t+1+(ev.asof==0?1000: -1));});}});
 test("triangle",[&]{Config c{"A",{{"ab","A","B",1000000,2000000,30},{"bc","B","C",1000000,2000000,30},{"ca","C","A",1000000,1000000,30}},{1000,10000},10,1,1000,100};Engine e(c);auto r=e.apply({1,t,false,{{"ab",1000000,2000000}}},t);CHECK(r.best&&e.routes()[r.best->route].n==3);});
 test("four hop opt-in",[&]{Config c{"A",{{"ab","A","B",1000000,2000000,30},{"bc","B","C",1000000,2000000,30},{"cd","C","D",1000000,2000000,30},{"da","D","A",1000000,1000000,30}},{1000},10,1,1000,100,4};Engine e(c);auto r=e.apply({1,t,false,{{"ab",1000000,2000000}}},t);CHECK(r.best&&e.routes()[r.best->route].n==4);});
 test("cost filter",[&]{auto c=fixture(2);c.fixed=100000000;Engine e(c);CHECK(!e.apply({1,t,false,{{"p0-a",100000000,100000000}}},t).best);});
 test("per-event costs preserve configured default", [&]{
  auto c=fixture(1);
  c.fixed=100000000;
  Engine e(c);
  const auto updates=std::vector<Update>{{"p0-a",100000000,100000000}};
  CHECK(e.apply({1,t,false,updates},t,0).best);
  CHECK(!e.apply({2,t,false,updates},t).best);
 });
 test("route cap fail closed",[]{auto c=fixture(3);c.max_routes=1;rejects([&]{Engine e(c);});});
 test("batch route dedup",[&]{Engine e(fixture(1));auto r=e.apply({1,t,false,{{"p0-a",100000000,100000000},{"p0-b",105000000,100000000}}},t);CHECK(r.evaluated==2);});
 std::cout<<passed<<" tests passed\n";
}
