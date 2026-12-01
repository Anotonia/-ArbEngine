#include "engine.hpp"
#include <iostream>
#include <random>
using namespace arb;
#define CHECK(x) if(!(x))throw std::runtime_error(#x)
template<class F> void rejects(F f){bool yes=false;try{f();}catch(const std::exception&){yes=true;}CHECK(yes);}
int main(){int passed=0;auto test=[&](const char* n,auto f){try{f();++passed;std::cout<<"PASS "<<n<<'\n';}catch(const std::exception& e){std::cerr<<"FAIL "<<n<<": "<<e.what()<<'\n';std::exit(1);}};I t=1000;
 test("known quote",[]{CHECK(quote(1000,10000,10000,30)==906);});
 test("full uint64 exactness",[]{U m=~U(0);CHECK(quote(1,1,m,0)==m/2);CHECK(quote(m,m,m,0)==m/2);});
 test("10000 randomized quotes vs independent arbitrary precision",[]{std::mt19937_64 g(42);for(int i=0;i<10000;++i){U a=g(),b=g()|1,c=g()|1,f=g()%10000;boost::multiprecision::cpp_int n=boost::multiprecision::cpp_int(a)*(10000-f)*c,d=boost::multiprecision::cpp_int(b)*10000+boost::multiprecision::cpp_int(a)*(10000-f);CHECK(quote(a,b,c,f)==(n/d).convert_to<U>());}});
 test("discovery incremental",[&]{Engine e(fixture(3));auto r=e.apply({1,t,false,{{"p0-a",100000000,100000000}}},t);CHECK(r.best&&r.best->net>0&&r.evaluated<e.routes().size());});
 test("gap and sticky halt",[&]{Engine e(fixture(2));rejects([&]{e.apply({2,t,false,{{"p0-a",1,1}}},t);});CHECK(e.halted());rejects([&]{e.apply({1,t,false,{{"p0-a",1,1}}},t);});});
 test("atomic invalid batch",[&]{Engine e(fixture(2));auto old=e.pools()[0].ra;rejects([&]{e.apply({1,t,false,{{"p0-a",1,1},{"bad",1,1}}},t);});CHECK(e.pools()[0].ra==old);});
 test("duplicate pool update",[&]{Engine e(fixture(2));rejects([&]{e.apply({1,t,false,{{"p0-a",1,1},{"p0-a",2,2}}},t);});});
 test("stale future reorg",[&]{for(auto ev:std::vector<Event>{{1,0,false,{{"p0-a",1,1}}},{1,t+1,false,{{"p0-a",1,1}}},{1,t,true,{{"p0-a",1,1}}}}){Engine e(fixture(2));rejects([&]{e.apply(ev,t+1+(ev.asof==0?1000: -1));});}});
 test("triangle",[&]{Config c{"A",{{"ab","A","B",1000000,2000000,30},{"bc","B","C",1000000,2000000,30},{"ca","C","A",1000000,1000000,30}},{1000,10000},10,1,1000,100};Engine e(c);auto r=e.apply({1,t,false,{{"ab",1000000,2000000}}},t);CHECK(r.best&&e.routes()[r.best->route].n==3);});
 test("four hop opt-in",[&]{Config c{"A",{{"ab","A","B",1000000,2000000,30},{"bc","B","C",1000000,2000000,30},{"cd","C","D",1000000,2000000,30},{"da","D","A",1000000,1000000,30}},{1000},10,1,1000,100,4};Engine e(c);auto r=e.apply({1,t,false,{{"ab",1000000,2000000}}},t);CHECK(r.best&&e.routes()[r.best->route].n==4);});
 test("cost filter",[&]{auto c=fixture(2);c.fixed=100000000;Engine e(c);CHECK(!e.apply({1,t,false,{{"p0-a",100000000,100000000}}},t).best);});
 test("route cap fail closed",[]{auto c=fixture(3);c.max_routes=1;rejects([&]{Engine e(c);});});
 test("batch route dedup",[&]{Engine e(fixture(1));auto r=e.apply({1,t,false,{{"p0-a",100000000,100000000},{"p0-b",105000000,100000000}}},t);CHECK(r.evaluated==2);});
 std::cout<<passed<<" tests passed\n";
}
