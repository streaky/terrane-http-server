
{% if data.has-paths %}private function append-openapi-member string; members string, entry string
    if members == ''
        return entry
    return members + ',' + entry

private function render-openapi string; {{ data.parameters }}
    paths string = ''
{{ data.paths-source }}    return {{ data.document-start }} + paths + {{ data.document-end }}

private function mounted-openapi-json string; app ref application
    return render-openapi; {{ data.active-arguments }}

public function openapi-json string;
    return render-openapi; {{ data.all-arguments }}
{% else %}public function openapi-json string;
    return {{ data.document-start }} + {{ data.document-end }}

private function mounted-openapi-json string; _app ref application
    return openapi-json;
{% endif %}
private class openapi-controller implements controller
    private schema string

    function construct; schema string
        this.schema = move schema

    consuming function routes routes; registered-routes routes
        return registered-routes.endpoint; (instance http-method::get;), '/openapi.json', this.openapi-handler

    async function openapi-handler wire-response; _request incoming-request
        return encoded-response; 200, 'application/json', this.schema

public function publish-openapi application; app application
    schema = mounted-openapi-json; app
    return app.mount; '/', (instance openapi-controller; move schema)
