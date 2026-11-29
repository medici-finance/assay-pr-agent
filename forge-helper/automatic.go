package main

import (
	"encoding/json"

	"github.com/medici-finance/assay/tools/desk/forgechange"
)

type automaticContext struct {
	describedChange
	AuthorID     int64 `json:"authorId,omitempty"`
	Draft        *bool `json:"draft"`
	SourceRepoID int64 `json:"sourceRepoId,omitempty"`
	TargetRepoID int64 `json:"targetRepoId,omitempty"`
}

func (c *forgeCapture) automaticContext(change forgechange.Change, forge string) automaticContext {
	result := automaticContext{describedChange: c.describe(change, forge)}
	type branch struct {
		Repo struct {
			ID int64 `json:"id"`
		} `json:"repo"`
	}
	var fields struct {
		Draft *bool `json:"draft"`
		User  struct {
			ID   int64  `json:"id"`
			Type string `json:"type"`
		} `json:"user"`
		Head   branch `json:"head"`
		Base   branch `json:"base"`
		Author struct {
			ID  int64 `json:"id"`
			Bot bool  `json:"bot"`
		} `json:"author"`
		Source  int64 `json:"source_project_id"`
		Target  int64 `json:"target_project_id"`
		Project int64 `json:"project_id"`
	}
	if c.overflow || json.Unmarshal(c.payload, &fields) != nil {
		return result
	}
	result.Draft = fields.Draft
	if forge == "github" && fields.User.Type == "User" {
		result.AuthorID = fields.User.ID
		result.SourceRepoID = fields.Head.Repo.ID
		result.TargetRepoID = fields.Base.Repo.ID
	}
	if forge == "gitlab" && !fields.Author.Bot && fields.Project == fields.Target {
		result.AuthorID = fields.Author.ID
		result.SourceRepoID = fields.Source
		result.TargetRepoID = fields.Target
	}
	return result
}
