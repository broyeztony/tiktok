introduction
terminal
	- the CLI
 	- has naturally a ierarchical strucuture
	- locate AWS resources, find testing material, read memories
	- but core is the tracer
browser
	- tracer is a server
		- run a request
		- status code / response
		- the path traversed
		- all the side effects
		- compare how the same request runs in a 2 differents environments
back to the slides, the back story
first incarnation: can I run the pipeline on my local machine
	- I need to secure that pipeline: cryptographic token between player <-> SR, betweem player <-> edges
	- need a quick feedback loop (deploying to staging and looking for logs is slow). Also AI-native
	- turns out these components are runnable entirely on my local machine
2nd iteration: expand the capbilities, the tracer
	- first iteration: send a curl -> simulated env -> (status code, response)
	- I want, not only to see the output for a particular input but
		- see the route between the player and the content files
		- see the side effects:
			- token claim
			- how the cache is updated (controlled by cache policies)
			- which path patterns are activated
			- if refusal: see which code path led to that
			- headers sent to the next hop (origin request policy)
			- see if the response is re-written (manifest rewritter)
	- harness adds instrumentation to the actual code -> logs events -> debug infos are reconstructed a posteriori
		- we can not pause/resume like in a real debugger
3rd iteration: 
	- previous iterations makes it possible to replay a request against a deployed configuration of the system 
	- I want to replay against a hypothetical configuration of the system
		- different VCL code logic or javascript code
		- what if the key sync is delayed or break ?
		- what if the token has expired or s signed for a different path ...
Last incarnation of this idea
	- previous step make it possible to override many aspect of the sytem to create a custom configuration
	- can we see if the rules of the systen (invariants) still holds for every possible combinations of parameters
		- not only the combinations that are meaningful -> all the combinations
		- uncover weaknesses but also real corner cases


