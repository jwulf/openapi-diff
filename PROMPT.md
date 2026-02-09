
Create a utility that enables us to examine the diff between branches of the repo 
github.com:camunda/camunda.

On the stable/8.8 branch we are examining the file zeebe/gateway-protocol/src/main/proto/rest-api.yaml.

On main, we are comparing it with the multi-part spec in the directory zeebe/gateway-protocol/src/main/proto/v2.

One possibility is to use the tool: https://github.com/OpenAPITools/openapi-diff

What we want to achieve: 

We want a script that compares the two files and outputs the diff. Additionally, we want to visualise this diff in a graphical way, similar to a git diff. 
